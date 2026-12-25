# xmp_watch.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What RAW editors changed in the XMP files of the media.

darktable, Lightroom, RapidRAW… write the rating, the colour label, the
keywords and sometimes the caption into the XMP file beside a photo
(`xmp`). A sidecar modified after the media last changed in Carnet was
changed by another program: what it says then becomes the media's, and
Carnet writes it back into the other style of sidecar. Lightroom writes
inside the JPEGs instead: what it changed there since Carnet last read
them is taken too, though Carnet never writes there.

Only what a file holds is taken (a property it lacks changes nothing),
darktable's own tags (darktable|…) are left out. This module does not
import GTK.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .db import Media
from .xmp import (BOTH, DARKTABLE_LABELS, LABEL_NAMES,
                  darktable_sidecar_path, gexiv2, read_values,
                  sidecar_paths, written_by_darktable,
                  writes_inside)

MARGIN = 2.0            # seconds: Carnet's own writing just after a change
SYNCED = ('rating', 'label', 'tags', 'caption')


@dataclass
class Outside:
    """A media's fields as another program left them."""

    uuid: str
    sidecar: Path
    values: dict[str, object] = field(default_factory=dict)
    program: str = ''           # its name when it says it ('' unknown)


# Marks a program leaves in what it writes (a namespace of its own),
# and its name as people know it.
PROGRAMS = ((b'darktable:xmp_version', 'darktable'),
            (b'ns.adobe.com/camera-raw-settings', 'Lightroom'),
            (b'ns.adobe.com/lightroom', 'Lightroom'),
            (b'digikam.org', 'digiKam'),
            (b'ns.photomechanic.com', 'Photo Mechanic'),
            (b'ns.phaseone.com', 'Capture One'),
            (b'ns.camerabits.com', 'Photo Mechanic'),
            (b'rapidraw', 'RapidRAW'))
READ = 512 * 1024       # the XMP of a JPEG is at its start


def program_of(path: Path) -> str:
    """Which program wrote that sidecar or that JPEG, when it says it
    ('' when it does not, or cannot be read)."""
    try:
        with open(path, 'rb') as stream:
            head = stream.read(READ)
    except OSError:
        return ''
    lowered = head.lower()
    for mark, name in PROGRAMS:
        if mark.lower() in lowered:
            return name
    return ''


def _stamp(text: str) -> float:
    """Seconds of an ISO UTC time ('' -> 0)."""
    if not text:
        return 0.0
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00')) \
            .timestamp()
    except ValueError:
        return 0.0


def sidecar_fields(path: Path, darktable: bool = False
                   ) -> dict[str, object]:
    """Rating, label, tags and caption a sidecar holds (only those it
    has). In a darktable sidecar (x.NEF.xmp) written by darktable, the
    label is its colorlabels, else xmp:Label."""
    raw = read_values(path)
    found: dict[str, object] = {}
    if 'rating' in raw and raw['rating']:
        try:
            rating = int(float(raw['rating'][0]))
        except ValueError:
            rating = None
        if rating is not None:
            # darktable once wrote 6 for a rejected photo.
            found['rating'] = -1 if rating in (-1, 6) else \
                max(0, min(5, rating))
    numbers = {v: k for k, v in DARKTABLE_LABELS.items()}
    names = {v.casefold(): k for k, v in LABEL_NAMES.items()}
    if darktable and ('label_number' in raw
                      or written_by_darktable(path)):
        labels = [numbers[n] for n in raw.get('label_number', [])
                  if n in numbers]
        found['label'] = labels[0] if labels else ''
    elif 'label_name' in raw:
        values = raw['label_name']
        found['label'] = names.get(values[0].strip().casefold(), '') \
            if values else ''
    if 'tags' in raw:
        found['tags'] = [t for t in raw['tags']
                         if t and not t.startswith('darktable|')]
    if 'caption' in raw and raw['caption']:
        found['caption'] = raw['caption'][0]
    return found


def _differs(item: Media, values: dict[str, object]) -> dict[str, object]:
    changed = {}
    for key, value in values.items():
        mine = getattr(item, key)
        if key == 'tags':
            if sorted(set(value)) != sorted(set(mine)):
                changed[key] = list(dict.fromkeys(value))
        elif value != mine:
            changed[key] = value
    return changed


def look(items: list[tuple[Media, Path]], seen: dict[Path, float],
         stamps: dict[str, int] | None = None,
         said: dict[str, dict[str, object]] | None = None
         ) -> list[Outside]:
    """The media whose sidecars another program changed since Carnet
    last changed them. `seen` (sidecar -> mtime) spares reading files
    already read, and is updated. `stamps` (file -> mtime_ns when
    Carnet wrote it, or read a JPEG) tells Carnet's own writing for sure;
    `said` (media uuid -> values) is what the JPEGs said inside then."""
    stamps, said = stamps or {}, said or {}
    found = []
    for item, path in items:
        if writes_inside(path):
            change = _changed_inside(item, path, seen, stamps,
                                     said.get(item.uuid))
            if change is not None:
                found.append(change)
                continue
        newest = None
        for sidecar in sidecar_paths(path):
            try:
                status = sidecar.stat()
            except OSError:
                continue
            mtime = status.st_mtime
            if seen.get(sidecar) == mtime:
                continue
            seen[sidecar] = mtime
            written = stamps.get(str(sidecar))
            if written is not None:
                if status.st_mtime_ns == written:
                    continue            # as Carnet wrote it
            elif mtime <= _stamp(item.updated_at) + MARGIN:
                continue                # Carnet's, or older than it
            if newest is None or mtime > newest[0]:
                newest = (mtime, sidecar)
        if newest is None:
            continue
        try:
            values = sidecar_fields(
                newest[1], newest[1] == darktable_sidecar_path(path))
        except (OSError, UnicodeDecodeError, ValueError, SyntaxError):
            continue                    # being written, or not XMP
        changed = _differs(item, values)
        if changed:
            found.append(Outside(item.uuid, newest[1], changed,
                                 program_of(newest[1])))
    return found


def _changed_inside(item: Media, path: Path, seen: dict[Path, float],
                    stamps: dict[str, int],
                    said: dict[str, object] | None) -> Outside | None:
    """A JPEG that another program (Lightroom…) wrote into since Carnet
    last read it (it said `said`): the rating, label, keywords and
    caption changed there."""
    written = stamps.get(str(path))
    if written is None or gexiv2() is None:
        return None             # never read here: the writer does it
    try:
        status = path.stat()
    except OSError:
        return None
    if seen.get(path) == status.st_mtime:
        return None
    seen[path] = status.st_mtime
    if status.st_mtime_ns == written:
        return None             # as it was
    try:
        values = changed_since(inside_values(path), said)
    except OSError:
        return None             # being written: read again next time
    changed = _differs(item, values)
    return Outside(item.uuid, path, changed, program_of(path)) \
        if changed else None


def apply(item: Media, outside: Outside) -> None:
    """Give a media what the other program set."""
    for key, value in outside.values.items():
        setattr(item, key, value)
    # A position, a place another program wrote: theirs, not a track's
    # nor Carnet's.
    if 'latitude' in outside.values:
        item.position_source = ''
    if 'place' in outside.values:
        item.place_auto = False


# -- what a file holds before Carnet writes into it ------------------------

def changed_since(values: dict[str, object],
                  said: dict[str, object] | None) -> dict[str, object]:
    """Of what a JPEG says inside, what is no longer as it said before
    (everything if that is not known: Carnet itself wrote it then)."""
    return {key: value for key, value in values.items()
            if key in SYNCED and (said is None or said.get(key) != value)}


def file_values(path: Path, style: str = BOTH) -> dict[str, object]:
    """What the sidecars of a media already say: caption, tags, place, people, rating, label,
    author, rights (only those it has). Raises OSError if unreadable."""
    found: dict[str, object] = {}
    sidecars = []
    for sidecar in sidecar_paths(path, style):
        try:
            sidecars.append((sidecar.stat().st_mtime_ns, sidecar))
        except OSError:
            continue
    for _mtime, sidecar in sorted(sidecars):    # the newest wins
        try:
            values = sidecar_fields(
                sidecar, sidecar == darktable_sidecar_path(path))
            raw = read_values(sidecar)
        except (UnicodeDecodeError, ValueError, SyntaxError) as error:
            raise OSError(f'{sidecar.name}: {error}') from error
        for attribute in ('place', 'people', 'author', 'rights'):
            items = [v for v in raw.get(attribute, []) if v]
            if items:
                values[attribute] = items if attribute == 'people' \
                    else items[0]
        if 'place' not in values:      # a town and a country only
            town = ', '.join(v for v in (
                next(iter(raw.get('city', [])), '').strip(),
                next(iter(raw.get('country', [])), '').strip()) if v)
            if town:
                values['place'] = town
        latitude = _coordinate(next(iter(raw.get('gps_latitude', [])), ''))
        longitude = _coordinate(next(iter(raw.get('gps_longitude', [])),
                                     ''))
        if latitude is not None and longitude is not None:
            values['latitude'], values['longitude'] = latitude, longitude
        found.update(values)
    return found


def _coordinate(text: str) -> float | None:
    """A coordinate of XMP ('13,30.72N', '13,30,43.2N' or '13.512N')."""
    text = text.strip()
    if len(text) < 2 or text[-1].upper() not in 'NSEW':
        return None
    try:
        parts = [float(p) for p in text[:-1].split(',')]
    except ValueError:
        return None
    if not 1 <= len(parts) <= 3:
        return None
    value = sum(p / 60 ** i for i, p in enumerate(parts))
    if text[-1].upper() in 'SW':
        value = -value
    return round(value, 6) if abs(value) <= 180 else None


def inside_values(path: Path) -> dict[str, object]:
    """The same, inside a JPEG. Raises OSError if unreadable."""
    from gi.repository import GLib
    metadata = gexiv2().Metadata()
    try:
        metadata.open_path(str(path))
    except GLib.Error as error:
        raise OSError(error.message) from error

    def text(*tags: str) -> str:
        for tag in tags:
            try:
                value = metadata.get_tag_string(tag) \
                    if metadata.has_tag(tag) else ''
            except GLib.Error:
                value = ''
            value = (value or '').strip()
            if value.startswith('lang="'):
                value = value.split('" ', 1)[1] if '" ' in value else ''
            if value:
                return value
        return ''

    def many(*tags: str) -> list[str]:
        values = []
        for tag in tags:
            try:
                found = metadata.get_tag_multiple(tag) \
                    if metadata.has_tag(tag) else []
            except GLib.Error:
                found = []
            values += [v.strip() for v in found or [] if v.strip()]
        return list(dict.fromkeys(values))

    found: dict[str, object] = {}
    caption = text('Xmp.dc.description', 'Iptc.Application2.Caption',
                   'Exif.Image.ImageDescription')
    if caption:
        found['caption'] = caption
    tags = [t for t in many('Xmp.dc.subject', 'Iptc.Application2.Keywords')
            if not t.startswith('darktable|')]
    if tags:
        found['tags'] = tags
    place = text('Xmp.iptc.Location', 'Iptc.Application2.SubLocation')
    if place:
        found['place'] = place
    people = many('Xmp.iptcExt.PersonInImage')
    if people:
        found['people'] = people
    rating = text('Xmp.xmp.Rating')
    if rating:
        try:
            number = int(float(rating))
        except ValueError:
            number = 0
        if number:
            found['rating'] = -1 if number in (-1, 6) else \
                max(0, min(5, number))
    label = text('Xmp.xmp.Label').casefold()
    names = {v.casefold(): k for k, v in LABEL_NAMES.items()}
    if label in names:
        found['label'] = names[label]
    author = next(iter(many('Xmp.dc.creator')), '') or text(
        'Iptc.Application2.Byline', 'Exif.Image.Artist')
    if author:
        found['author'] = author
    rights = text('Xmp.dc.rights', 'Iptc.Application2.Copyright',
                  'Exif.Image.Copyright')
    if rights:
        found['rights'] = rights
    return found
