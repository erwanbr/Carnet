# exif.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""EXIF data of photos, read without a library.

The orientation (cameras store how they were held instead of rotating the
pixels, and GTK's own image loaders ignore it), the date the photo was
taken, the camera, lens, size and GPS position, and the JPEG preview that
RAW files embed. Handles JPEG files, TIFF based RAW files (NEF, CR2, ARW,
DNG…), Fujifilm RAF and Canon CR3; exiv2 (GExiv2), when installed, for
the others.
"""

from __future__ import annotations

import re
import struct
from datetime import datetime
from fractions import Fraction
from pathlib import Path

ORIENTATION_TAG = 0x0112
_HEAD_BYTES = 256 * 1024   # the EXIF block sits at the start of the file


def orientation(path: str | Path) -> int:
    """The EXIF orientation (1 to 8) of an image; 1 when there is none."""
    try:
        with open(path, 'rb') as handle:
            data = handle.read(_HEAD_BYTES)
    except OSError:
        return 1
    if data[:2] == b'\xff\xd8':
        return _jpeg_orientation(data)
    if data[:4] in (b'II*\x00', b'MM\x00*'):
        return _tiff_orientation(data)
    if container(data) in (RAF, CR3):
        return read_metadata(path)['orientation']
    return 1


def _jpeg_orientation(data: bytes) -> int:
    """Walk the JPEG segments up to the image data, looking for EXIF."""
    position = 2
    while position + 4 <= len(data) and data[position] == 0xFF:
        marker = data[position + 1]
        if marker == 0xFF:               # fill byte
            position += 1
            continue
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            position += 2                # markers without a length
            continue
        if marker in (0xD9, 0xDA):       # end of image, start of scan
            break
        length = struct.unpack('>H', data[position + 2:position + 4])[0]
        segment = data[position + 4:position + 2 + length]
        if marker == 0xE1 and segment.startswith(b'Exif\x00\x00'):
            return _tiff_orientation(segment[6:])
        position += 2 + length
    return 1


def _tiff_orientation(tiff: bytes) -> int:
    """Read the orientation tag of the first IFD of a TIFF structure."""
    order = {b'II': '<', b'MM': '>'}.get(tiff[:2])
    if order is None:
        return 1
    try:
        magic, ifd = struct.unpack(order + 'HI', tiff[2:8])
        if magic != 42:
            return 1
        (count,) = struct.unpack(order + 'H', tiff[ifd:ifd + 2])
        for index in range(count):
            entry = ifd + 2 + 12 * index
            tag, kind = struct.unpack(order + 'HH', tiff[entry:entry + 4])
            if tag == ORIENTATION_TAG and kind == 3:   # 3: SHORT
                (value,) = struct.unpack(order + 'H',
                                         tiff[entry + 8:entry + 10])
                return value if 1 <= value <= 8 else 1
    except struct.error:
        pass   # truncated or corrupt: treat as not rotated
    return 1


# -- metadata of photos ---------------------------------------------------

_HEADER_BYTES = 1024 * 1024   # IFDs of RAW files sit in the first megabyte
_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8,
               11: 4, 12: 8}

MAKE, MODEL, ORIENTATION = 0x010F, 0x0110, 0x0112
IMAGE_WIDTH, IMAGE_LENGTH, COMPRESSION = 0x0100, 0x0101, 0x0103
STRIP_OFFSETS, STRIP_BYTES = 0x0111, 0x0117
SUB_IFDS, EXIF_IFD, GPS_IFD = 0x014A, 0x8769, 0x8825
JPEG_OFFSET, JPEG_LENGTH = 0x0201, 0x0202
COLOR_SPACE, INTEROP_IFD, MAKER_NOTE = 0xA001, 0xA005, 0x927C
DNG_VERSION, DNG_PREVIEW_COLORS = 0xC612, 0xC71A
NIKON_COLOR_SPACE = 0x001E
DATE_TIME, DATE_ORIGINAL = 0x0132, 0x9003
OFFSET_TIME, OFFSET_ORIGINAL = 0x9010, 0x9011
PIXEL_X, PIXEL_Y, LENS_MODEL = 0xA002, 0xA003, 0xA434
EXPOSURE = {'shutter': 0x829A, 'aperture': 0x829D, 'iso': 0x8827,
            'focal': 0x920A}
EXPOSURE_INDEX = 0x8832         # the ISO, when above 65535


class _Tiff:
    """Random access to the IFDs of a TIFF structure (EXIF or RAW)."""

    def __init__(self, data: bytes):
        self.data = data
        self.order = {b'II': '<', b'MM': '>'}[data[:2]]
        self.first = struct.unpack(self.order + 'I', data[4:8])[0]

    def ifd(self, offset: int) -> tuple[dict[int, tuple], int]:
        """The entries (tag -> (type, count, value field)) and next IFD."""
        order, data = self.order, self.data
        (count,) = struct.unpack(order + 'H', data[offset:offset + 2])
        entries = {}
        for index in range(count):
            start = offset + 2 + 12 * index
            tag, kind, number = struct.unpack(order + 'HHI',
                                              data[start:start + 8])
            entries[tag] = (kind, number, start + 8)
        end = offset + 2 + 12 * count
        (following,) = struct.unpack(order + 'I', data[end:end + 4])
        return entries, following

    def values(self, entry: tuple) -> list:
        kind, number, field_at = entry
        size = _TYPE_SIZES.get(kind, 1) * number
        if size > 4:
            (field_at,) = struct.unpack(self.order + 'I',
                                        self.data[field_at:field_at + 4])
        raw = self.data[field_at:field_at + size]
        if len(raw) < size:
            raise struct.error('value outside the data read')
        if kind == 2:
            return [raw.split(b'\0', 1)[0].decode('utf-8', 'replace')
                    .strip()]
        if kind in (5, 10):
            fmt = 'I' if kind == 5 else 'i'
            pairs = struct.unpack(f'{self.order}{2 * number}{fmt}', raw)
            return [a / b if b else 0.0
                    for a, b in zip(pairs[::2], pairs[1::2])]
        fmt = {1: 'B', 3: 'H', 4: 'I', 6: 'b', 8: 'h', 9: 'i'}.get(kind)
        if fmt is None:
            return list(raw)
        return list(struct.unpack(f'{self.order}{number}{fmt}', raw))

    def value(self, entries: dict, tag: int, default=None):
        try:
            found = self.values(entries[tag])
        except (KeyError, struct.error):
            return default
        return found[0] if found else default


def _exif_tiff(data: bytes) -> bytes | None:
    """The TIFF structure of a JPEG's EXIF block or of a TIFF/RAW file."""
    if data[:2] == b'\xff\xd8':
        position = 2
        while position + 4 <= len(data) and data[position] == 0xFF:
            marker = data[position + 1]
            if marker == 0xFF:
                position += 1
                continue
            if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
                position += 2
                continue
            if marker in (0xD9, 0xDA):
                break
            length = struct.unpack('>H', data[position + 2:position + 4])[0]
            segment = data[position + 4:position + 2 + length]
            if marker == 0xE1 and segment.startswith(b'Exif\x00\x00'):
                return segment[6:]
            position += 2 + length
        return None
    if data[:4] in (b'II*\x00', b'MM\x00*') or data[:4] == b'IIRO' or \
            data[:4] == b'IIU\x00':
        return data
    return None


def _jpeg_size(data: bytes) -> tuple[int, int]:
    """Width and height from a JPEG's frame header (0, 0 if not found)."""
    position = 2
    while position + 9 <= len(data) and data[position] == 0xFF:
        marker = data[position + 1]
        if marker == 0xFF:
            position += 1
            continue
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            position += 2
            continue
        if marker == 0xDA:
            break
        length = struct.unpack('>H', data[position + 2:position + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(
                '>HH', data[position + 5:position + 9])
            return width, height
        position += 2 + length
    return 0, 0


def _exif_date(text) -> str:
    """'2026:12:02 14:05:09' -> '2026-12-02T14:05:09' ('' if invalid)."""
    if not isinstance(text, str) or len(text) < 19:
        return ''
    date, time = text[:10].replace(':', '-'), text[11:19]
    candidate = f'{date}T{time}'
    try:
        datetime.fromisoformat(candidate)
    except ValueError:
        return ''
    return candidate


def _offset_minutes(text) -> int | None:
    """'+01:00' -> 60 (None if it is not a time zone)."""
    match = re.fullmatch(r'([+-])(\d\d):?([0-5]\d)', str(text or '').strip())
    if match is None:
        return None
    minutes = int(match.group(2)) * 60 + int(match.group(3))
    minutes = -minutes if match.group(1) == '-' else minutes
    return minutes if -12 * 60 <= minutes <= 14 * 60 else None


def _exif_entries(path: str | Path) -> tuple[_Tiff, dict] | None:
    """The EXIF block of a photo (how it was taken) and its entries."""
    try:
        with open(path, 'rb') as handle:
            data = handle.read(_HEAD_BYTES)
            kind = container(data)
            if kind == CR3:
                data = _cr3(handle).get('CMT2') or b''
            elif kind == RAF:           # the EXIF of its JPEG
                where = _raf_jpeg(handle)
                if where is None:
                    return None
                handle.seek(where[0])
                data = handle.read(min(where[1], _HEAD_BYTES))
            elif data[:2] in (b'II', b'MM'):    # RAW: a longer header
                data += handle.read(_HEADER_BYTES - len(data))
            block = _exif_tiff(data)
            if block is None:
                return None
            tiff = _Tiff(block)
            entries, _next = tiff.ifd(tiff.first)
            if kind != CR3:             # there, it is the EXIF already
                entries, _next = tiff.ifd(tiff.value(entries, EXIF_IFD))
    except (OSError, struct.error, KeyError, TypeError, ValueError):
        return None
    return tiff, entries


def utc_offset(path: str | Path) -> int | None:
    """The time zone the camera was set to when it took this photo, in
    minutes from UTC, summer time included (None if it did not say)."""
    found = _exif_entries(path)
    if found is None:
        return None
    tiff, entries = found
    for tag in (OFFSET_ORIGINAL, OFFSET_TIME):
        minutes = _offset_minutes(tiff.value(entries, tag))
        if minutes is not None:
            return minutes
    return None


def read_exposure(path: str | Path) -> dict[str, float]:
    """How a photo was taken: shutter (seconds), aperture (f-number), iso
    and focal (mm). What the camera did not say is left out."""
    found = _exif_entries(path)
    if found is not None:
        tiff, entries = found
        said = {name: tiff.value(entries, tag)
                for name, tag in EXPOSURE.items()}
        if said['iso'] == 65535:        # too high for its field
            said['iso'] = tiff.value(entries, EXPOSURE_INDEX)
    else:
        said = _exposure_of_gexiv2(path)
    return {name: float(value) for name, value in said.items()
            if isinstance(value, (int, float)) and value > 0}


def _exposure_of_gexiv2(path: str | Path) -> dict:
    """The same from exiv2, for the formats this module does not read."""
    metadata = _open_with_gexiv2(path)
    said = {}
    for name, tag in (('shutter', 'ExposureTime'), ('aperture', 'FNumber'),
                      ('iso', 'ISOSpeedRatings'), ('focal', 'FocalLength')):
        try:
            text = metadata.try_get_tag_string(f'Exif.Photo.{tag}')
            said[name] = float(Fraction(text.split()[0]))
        except Exception:   # noqa: BLE001 - not said, or no exiv2
            pass
    return said


def all_tags(path: str | Path) -> list[tuple[str, str]]:
    """Every EXIF field of a photo in words, as exiv2 says them (nothing
    without it); the blocks of data no one can read are left out."""
    metadata = _open_with_gexiv2(path)
    if metadata is None:
        return []
    found = []
    for tag in metadata.get_exif_tags():
        try:
            value = metadata.try_get_tag_interpreted_string(tag) or ''
        except Exception:   # noqa: BLE001 - a broken field
            continue
        value = value.strip()
        if value and len(value) <= 200 and value.isprintable():
            found.append((tag.removeprefix('Exif.'), value))
    return found


def _gps(tiff: _Tiff, entries: dict) -> tuple[float | None, float | None]:
    try:
        latitude = tiff.values(entries[2])
        longitude = tiff.values(entries[4])
    except (KeyError, struct.error):
        return None, None
    if len(latitude) != 3 or len(longitude) != 3:
        return None, None
    lat = latitude[0] + latitude[1] / 60 + latitude[2] / 3600
    lon = longitude[0] + longitude[1] / 60 + longitude[2] / 3600
    if tiff.value(entries, 1, 'N') == 'S':
        lat = -lat
    if tiff.value(entries, 3, 'E') == 'W':
        lon = -lon
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat, lon) == (0, 0):
        return None, None
    return round(lat, 6), round(lon, 6)


def read_metadata(path: str | Path) -> dict:
    """What a photo's EXIF data says about it.

    Keys: captured_at ('YYYY-MM-DDTHH:MM:SS' or ''), camera, lens, width,
    height (as shown, after rotation), latitude, longitude (or None) and
    orientation. Unknown values are empty; never raises for bad files.
    """
    found = _read_own(path)
    if not found['captured_at']:
        _complete_with_gexiv2(path, found)
    return found


def _read_own(path: str | Path) -> dict:
    found = {'captured_at': '', 'camera': '', 'lens': '', 'width': 0,
             'height': 0, 'latitude': None, 'longitude': None,
             'orientation': 1}
    kind = ''
    try:
        with open(path, 'rb') as handle:
            data = handle.read(_HEADER_BYTES)
            kind = container(data)
            if kind == RAF:             # the EXIF of its JPEG
                where = _raf_jpeg(handle)
                if where is None:
                    return found
                handle.seek(where[0])
                data = handle.read(min(where[1], _HEAD_BYTES))
            elif kind == CR3:
                _read_cr3(_cr3(handle), found)
                return _upright(found)
    except (OSError, struct.error, ValueError):
        return found
    if data[:2] == b'\xff\xd8' and kind != RAF:
        found['width'], found['height'] = _jpeg_size(data)
    block = _exif_tiff(data)
    if block is None:
        return found
    try:
        tiff = _Tiff(block)
        ifd0, _following = tiff.ifd(tiff.first)
        make = str(tiff.value(ifd0, MAKE, '') or '')
        model = str(tiff.value(ifd0, MODEL, '') or '')
        if make and model.lower().startswith(make.split()[0].lower()):
            make = ''
        if make.isupper():
            make = make.title()   # 'NIKON CORPORATION' -> 'Nikon …'
        found['camera'] = ' '.join(part for part in (make, model) if part)
        orientation = tiff.value(ifd0, ORIENTATION, 1)
        found['orientation'] = orientation if orientation in range(1, 9) \
            else 1
        found['captured_at'] = _exif_date(tiff.value(ifd0, DATE_TIME))
        if EXIF_IFD in ifd0:
            exif_ifd, _next = tiff.ifd(tiff.value(ifd0, EXIF_IFD))
            found['captured_at'] = (_exif_date(
                tiff.value(exif_ifd, DATE_ORIGINAL))
                or found['captured_at'])
            found['lens'] = str(tiff.value(exif_ifd, LENS_MODEL, '') or '')
            if not found['width']:
                found['width'] = int(tiff.value(exif_ifd, PIXEL_X, 0) or 0)
                found['height'] = int(tiff.value(exif_ifd, PIXEL_Y, 0) or 0)
        if GPS_IFD in ifd0:
            gps_ifd, _next = tiff.ifd(tiff.value(ifd0, GPS_IFD))
            found['latitude'], found['longitude'] = _gps(tiff, gps_ifd)
        if not found['width'] and SUB_IFDS in ifd0:
            for offset in tiff.values(ifd0[SUB_IFDS]):
                sub, _next = tiff.ifd(offset)
                width = int(tiff.value(sub, IMAGE_WIDTH, 0) or 0)
                if width > found['width']:
                    found['width'] = width
                    found['height'] = int(tiff.value(sub, IMAGE_LENGTH, 0)
                                          or 0)
    except (struct.error, KeyError, IndexError, TypeError, ValueError):
        pass
    return _upright(found)


def _upright(found: dict) -> dict:
    """Width and height as the photo is shown (turned if it was held
    upright)."""
    if found['orientation'] in (5, 6, 7, 8):
        found['width'], found['height'] = found['height'], found['width']
    return found


def _read_cr3(boxes: dict, found: dict) -> None:
    """The metadata of a CR3 file, from its TIFF blocks."""
    try:
        if 'CMT1' in boxes:
            tiff = _Tiff(boxes['CMT1'])
            ifd0, _next = tiff.ifd(tiff.first)
            make = str(tiff.value(ifd0, MAKE, '') or '')
            model = str(tiff.value(ifd0, MODEL, '') or '')
            if make and model.lower().startswith(make.split()[0].lower()):
                make = ''
            found['camera'] = ' '.join(p for p in (make, model) if p)
            orientation = tiff.value(ifd0, ORIENTATION, 1)
            found['orientation'] = orientation \
                if orientation in range(1, 9) else 1
            found['captured_at'] = _exif_date(tiff.value(ifd0, DATE_TIME))
            found['width'] = int(tiff.value(ifd0, IMAGE_WIDTH, 0) or 0)
            found['height'] = int(tiff.value(ifd0, IMAGE_LENGTH, 0) or 0)
        if 'CMT2' in boxes:
            tiff = _Tiff(boxes['CMT2'])
            exif_ifd, _next = tiff.ifd(tiff.first)
            found['captured_at'] = _exif_date(
                tiff.value(exif_ifd, DATE_ORIGINAL)) or found['captured_at']
            found['lens'] = str(tiff.value(exif_ifd, LENS_MODEL, '') or '')
            if not found['width']:
                found['width'] = int(tiff.value(exif_ifd, PIXEL_X, 0) or 0)
                found['height'] = int(tiff.value(exif_ifd, PIXEL_Y, 0) or 0)
        if 'CMT4' in boxes:
            tiff = _Tiff(boxes['CMT4'])
            gps_ifd, _next = tiff.ifd(tiff.first)
            found['latitude'], found['longitude'] = _gps(tiff, gps_ifd)
    except (struct.error, KeyError, IndexError, TypeError, ValueError):
        pass


def _open_with_gexiv2(path: str | Path):
    """The metadata of a file, read by exiv2 (None without it)."""
    try:
        import gi
        try:
            gi.require_version('GExiv2', '0.16')
        except ValueError:
            gi.require_version('GExiv2', '0.10')
        from gi.repository import GExiv2
        GExiv2.initialize()
        metadata = GExiv2.Metadata()
        metadata.open_path(str(path))
        return metadata
    except Exception:   # noqa: BLE001 - missing library or unreadable file
        return None


def _complete_with_gexiv2(path: str | Path, found: dict) -> None:
    """Fill what is missing with exiv2, when it is installed.

    It reads formats this module does not (HEIC, CR3, RAF, XMP…). GObject
    is loaded only on this path, so the command line never loads it.
    """
    metadata = _open_with_gexiv2(path)
    if metadata is None:
        return

    def tag(name: str) -> str:
        try:
            return metadata.try_get_tag_string(name) or ''
        except Exception:   # noqa: BLE001
            return ''

    for name in ('Exif.Photo.DateTimeOriginal', 'Exif.Image.DateTime',
                 'Xmp.exif.DateTimeOriginal', 'Xmp.photoshop.DateCreated',
                 'Xmp.xmp.CreateDate'):
        when = _exif_date(tag(name).replace('T', ' ')[:19])
        if when:
            found['captured_at'] = when
            break
    if not found['camera']:
        found['camera'] = tag('Exif.Image.Model')
    if not found['lens']:
        found['lens'] = tag('Exif.Photo.LensModel')
    if found['latitude'] is None:
        from .xmp import position
        where = position(metadata)
        if where is not None:
            found['latitude'] = round(where[0], 6)
            found['longitude'] = round(where[1], 6)


def is_adobe_rgb(path: str | Path) -> bool:
    """Whether the camera took this photo in Adobe RGB, and so the JPEG
    preview of its RAW: cameras only say it in the EXIF data. A JPEG's own
    colour profile, which would come first, is not looked for."""
    try:
        with open(path, 'rb') as handle:
            data = handle.read(16)
            kind = container(data)
            if kind == CR3:
                block = _cr3(handle).get('CMT2')
                if not block:
                    return False
                tiff = _Tiff(block)
                return _says_adobe(tiff, tiff.ifd(tiff.first)[0], path)
            if kind == RAF:
                where = _raf_jpeg(handle)
                if where is None:
                    return False
                handle.seek(where[0])
            else:
                handle.seek(0)
            data = handle.read(_HEADER_BYTES if kind == TIFF
                               else _HEAD_BYTES)
        block = _exif_tiff(data)
        if block is None:
            return False
        tiff = _Tiff(block)
        ifd0, _next = tiff.ifd(tiff.first)
        if DNG_VERSION in ifd0:         # made by a converter: it says so
            offsets = tiff.values(ifd0[SUB_IFDS]) if SUB_IFDS in ifd0 else []
            said = [tiff.value(ifd, DNG_PREVIEW_COLORS) for ifd in
                    [ifd0] + [tiff.ifd(offset)[0] for offset in offsets]]
            if any(said):
                return 3 in said        # 3: Adobe RGB
        if EXIF_IFD not in ifd0:
            return False
        return _says_adobe(
            tiff, tiff.ifd(tiff.value(ifd0, EXIF_IFD))[0], path)
    except (OSError, struct.error, KeyError, IndexError, TypeError,
            ValueError):
        return False


def _says_adobe(tiff: _Tiff, exif_ifd: dict, path: str | Path) -> bool:
    space = tiff.value(exif_ifd, COLOR_SPACE)
    if space in (1, 2):                 # sRGB; Adobe RGB, for some
        return space == 2
    if INTEROP_IFD in exif_ifd:
        interop, _next = tiff.ifd(tiff.value(exif_ifd, INTEROP_IFD))
        index = tiff.value(interop, 1)
        if index in ('R03', 'R98'):
            return index == 'R03'
    if MAKER_NOTE in exif_ifd:          # NEF: only there
        _kind, size, field_at = exif_ifd[MAKER_NOTE]
        (start,) = struct.unpack(tiff.order + 'I',
                                 tiff.data[field_at:field_at + 4])
        note = tiff.data[start:start + size]
        if note.startswith(b'Nikon\0'):
            nikon = _Tiff(note[10:])
            said = nikon.value(nikon.ifd(nikon.first)[0], NIKON_COLOR_SPACE)
            if said is not None:
                return said == 2
    # Not sRGB, and named as cameras name their Adobe RGB photos.
    return space == 0xFFFF and Path(path).name.startswith('_')


def raw_preview(path: str | Path) -> bytes | None:
    """The largest JPEG preview embedded in a RAW file.

    NEF, CR2, ARW, DNG, PEF, ORF… (TIFF based), RAF and CR3 all keep
    one or more JPEG previews, the largest usually as big as the photo;
    exiv2 finds those of the others, when installed. None if there is
    none.
    """
    try:
        with open(path, 'rb') as handle:
            kind = container(handle.read(16))
            if kind == RAF:
                where = _raf_jpeg(handle)
                return _jpeg_at(handle, *where) if where else None
            if kind == CR3:
                for offset, length in sorted(_cr3(handle)['jpegs'],
                                             key=lambda j: -j[1]):
                    jpeg = _jpeg_at(handle, offset, length)
                    if jpeg is not None:
                        return jpeg
            elif kind == TIFF:
                handle.seek(0)
                found = _tiff_preview(handle)
                if found is not None:
                    return found
    except (OSError, struct.error, KeyError, IndexError, TypeError,
            ValueError):
        pass
    return _gexiv2_preview(path) if is_raw_name(path) else None


def is_raw_name(path: str | Path) -> bool:
    """Whether a file is a RAW file, by its extension (as media.is_raw,
    which this module does not import)."""
    return Path(path).suffix.lower() in RAW_SUFFIXES


RAW_SUFFIXES = frozenset({
    '.nef', '.nrw', '.cr2', '.cr3', '.crw', '.arw', '.srf', '.sr2', '.dng',
    '.raf', '.orf', '.rw2', '.pef', '.srw', '.x3f', '.3fr', '.iiq', '.erf',
    '.kdc', '.mrw', '.mos', '.gpr'})


def _tiff_preview(handle) -> bytes | None:
    """The largest JPEG of a TIFF based RAW file. Its IFDs are mostly in
    the first megabyte; those further are read too."""
    data = handle.read(_HEADER_BYTES)
    tiff = _Tiff(data)
    candidates = []
    seen = set()
    pending = [tiff.first]
    while pending and len(seen) < 32:
        offset = pending.pop()
        if not offset or offset in seen or offset > _MOST:
            continue
        if offset + 4096 > len(data):     # further in the file: read on
            more = handle.read(offset + 65536 - len(data))
            if not more:
                continue
            data += more
            tiff.data = data
        seen.add(offset)
        try:
            entries, following = tiff.ifd(offset)
        except struct.error:
            continue                    # cut or corrupt: the others
        pending.append(following)
        if SUB_IFDS in entries:
            pending.extend(tiff.values(entries[SUB_IFDS]))
        start = tiff.value(entries, JPEG_OFFSET)
        length = tiff.value(entries, JPEG_LENGTH)
        if start and length:
            candidates.append((length, start))
        elif tiff.value(entries, COMPRESSION) in (6, 7):
            strips = tiff.values(entries[STRIP_OFFSETS]) \
                if STRIP_OFFSETS in entries else []
            sizes = tiff.values(entries[STRIP_BYTES]) \
                if STRIP_BYTES in entries else []
            if len(strips) == 1 and len(sizes) == 1:
                candidates.append((sizes[0], strips[0]))
    for length, start in sorted(candidates, reverse=True):
        if 0 < length <= _MOST:
            preview = _jpeg_at(handle, start, length)
            if preview is not None:
                return preview
    return None


# -- RAW files that are not TIFF ------------------------------------------

TIFF, RAF, CR3 = 'tiff', 'raf', 'cr3'
_CR3_PREVIEW = bytes.fromhex('eaf42b5e1c984b88b9fbb7dc406e4d16')
_CR3_METADATA = bytes.fromhex('85c0b687820f11e08111f4ce462b6a48')
_MOST = 64 * 1024 * 1024        # never read more of a file than this


def container(head: bytes) -> str:
    """What holds a RAW file's data, from its first bytes: TIFF (most),
    RAF (Fujifilm) or CR3 (Canon, boxes like an MP4); '' if unknown."""
    if head[:4] in (b'II*\x00', b'MM\x00*', b'IIRO', b'IIU\x00'):
        return TIFF
    if head[:16] == b'FUJIFILMCCD-RAW ':
        return RAF
    if head[4:8] == b'ftyp' and head[8:12] == b'crx ':
        return CR3
    return ''


def _raf_jpeg(handle) -> tuple[int, int] | None:
    """Where the JPEG of a RAF file is (offset, length): in its header.
    It holds the camera's own EXIF (date, camera, orientation)."""
    handle.seek(84)
    offset, length = struct.unpack('>II', handle.read(8))
    return (offset, length) if offset and 0 < length <= _MOST else None


def _boxes(handle, start: int, end: int):
    """The boxes (type, start of their content, end) between two
    offsets of an ISO media file (CR3)."""
    position = start
    while position + 8 <= end:
        handle.seek(position)
        size, kind = struct.unpack('>I4s', handle.read(8))
        header = 8
        if size == 1:
            (size,) = struct.unpack('>Q', handle.read(8))
            header = 16
        elif size == 0:
            size = end - position
        if size < header:
            return
        yield kind, position + header, min(position + size, end)
        position += size


def _cr3(handle) -> dict:
    """What a CR3 file holds: its TIFF blocks CMT1 (camera, orientation),
    CMT2 (EXIF), CMT4 (GPS), and where its JPEGs are (offset, length):
    the full size one of its first track, the preview (PRVW)."""
    handle.seek(0, 2)
    size = handle.tell()
    found: dict = {'jpegs': []}
    for kind, start, end in _boxes(handle, 0, size):
        if kind == b'moov':
            for inner, istart, iend in _boxes(handle, start, end):
                handle.seek(istart)
                if inner == b'uuid' and handle.read(16) == _CR3_METADATA:
                    for tag, tstart, tend in _boxes(handle, istart + 16,
                                                    iend):
                        if tag in (b'CMT1', b'CMT2', b'CMT4') and \
                                tend - tstart < _MOST:
                            handle.seek(tstart)
                            found[tag.decode()] = handle.read(tend - tstart)
                elif inner == b'trak' and 'track' not in found:
                    found['track'] = True       # the first one only
                    jpeg = _first_sample(handle, istart, iend)
                    if jpeg is not None:
                        found['jpegs'].append(jpeg)
        elif kind == b'uuid':
            handle.seek(start)
            if handle.read(16) == _CR3_PREVIEW:
                for tag, tstart, tend in _boxes(handle, start + 24, end):
                    if tag == b'PRVW':
                        handle.seek(tstart + 12)
                        (length,) = struct.unpack('>I', handle.read(4))
                        if tstart + 16 + length <= tend:
                            found['jpegs'].append((tstart + 16, length))
    return found


def _first_sample(handle, start: int, end: int) -> tuple[int, int] | None:
    """Offset and length of the first sample of a track (mdia › minf ›
    stbl: stsz and co64)."""
    for name in (b'mdia', b'minf', b'stbl'):
        box = next(((s, e) for k, s, e in _boxes(handle, start, end)
                    if k == name), None)
        if box is None:
            return None
        start, end = box
    length = offset = 0
    for kind, bstart, _bend in _boxes(handle, start, end):
        handle.seek(bstart)
        if kind == b'stsz':
            fixed, count, first = struct.unpack('>4xIII', handle.read(16))
            length = fixed or (first if count else 0)
        elif kind in (b'co64', b'stco'):
            (count,) = struct.unpack('>4xI', handle.read(8))
            if count:
                wide = kind == b'co64'
                (offset,) = struct.unpack('>Q' if wide else '>I',
                                          handle.read(8 if wide else 4))
    if length and offset and length <= _MOST:
        return offset, length
    return None


def _jpeg_at(handle, offset: int, length: int) -> bytes | None:
    """The JPEG at that place of a file (None if it is not one)."""
    handle.seek(offset)
    data = handle.read(length)
    if len(data) == length and data[:2] == b'\xff\xd8':
        return data
    return None


def _gexiv2_preview(path: str | Path) -> bytes | None:
    """The largest preview exiv2 finds (formats this module does not
    read), or None."""
    try:
        import gi
        try:
            gi.require_version('GExiv2', '0.16')
        except ValueError:
            gi.require_version('GExiv2', '0.10')
        from gi.repository import GExiv2
        GExiv2.initialize()
        metadata = GExiv2.Metadata()
        metadata.open_path(str(path))
        previews = metadata.get_preview_properties() or []
        if not previews:
            return None
        largest = max(previews,
                      key=lambda p: p.get_width() * p.get_height())
        data = metadata.get_preview_image(largest).get_data()
    except Exception:   # noqa: BLE001 - missing library or unreadable file
        return None
    data = bytes(data) if data else b''
    return data if data[:2] == b'\xff\xd8' else None
