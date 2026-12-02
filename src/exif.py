# exif.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The EXIF orientation of a JPEG or TIFF file, read without a library.

Cameras store how they were held in this tag instead of rotating the
pixels; GTK's own image loaders ignore it, so covers rotate it themselves.
"""

from __future__ import annotations

import struct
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
