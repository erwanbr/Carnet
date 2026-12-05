# exif.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""EXIF data of photos, read without a library.

The orientation (cameras store how they were held instead of rotating the
pixels, and GTK's own image loaders ignore it), the date the photo was
taken, the camera, lens, size and GPS position, and the JPEG preview that
RAW files embed. Handles JPEG files and TIFF based RAW files.
"""

from __future__ import annotations

import struct
from datetime import datetime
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
DATE_TIME, DATE_ORIGINAL = 0x0132, 0x9003
PIXEL_X, PIXEL_Y, LENS_MODEL = 0xA002, 0xA003, 0xA434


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
    try:
        with open(path, 'rb') as handle:
            data = handle.read(_HEADER_BYTES)
    except OSError:
        return found
    if data[:2] == b'\xff\xd8':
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
    if found['orientation'] in (5, 6, 7, 8):
        found['width'], found['height'] = found['height'], found['width']
    return found


def _complete_with_gexiv2(path: str | Path, found: dict) -> None:
    """Fill what is missing with exiv2, when it is installed.

    It reads formats this module does not (HEIC, CR3, RAF, XMP…). GObject
    is loaded only on this path, so the command line never loads it.
    """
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
    except Exception:   # noqa: BLE001 - missing library or unreadable file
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
        try:
            ok, longitude, latitude, _altitude = metadata.try_get_gps_info()
        except Exception:   # noqa: BLE001
            ok = False
        if ok and (latitude, longitude) != (0, 0):
            found['latitude'] = round(latitude, 6)
            found['longitude'] = round(longitude, 6)


def raw_preview(path: str | Path) -> bytes | None:
    """The largest JPEG preview embedded in a TIFF based RAW file.

    NEF, CR2, ARW, DNG, PEF, ORF… all keep one or more JPEG previews,
    the largest usually as big as the photo. None if there is none.
    """
    try:
        with open(path, 'rb') as handle:
            data = handle.read(_HEADER_BYTES)
            block = _exif_tiff(data)
            if block is None or block is not data:
                return None
            tiff = _Tiff(data)
            candidates = []
            seen = set()
            pending = [tiff.first]
            while pending and len(seen) < 32:
                offset = pending.pop()
                if not offset or offset in seen or offset >= len(data):
                    continue
                seen.add(offset)
                entries, following = tiff.ifd(offset)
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
                handle.seek(start)
                preview = handle.read(length)
                if preview[:2] == b'\xff\xd8' and len(preview) == length:
                    return preview
    except (OSError, struct.error, KeyError, IndexError, TypeError):
        return None
    return None
