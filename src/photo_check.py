# photo_check.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Whether the file of a photo is whole.

A card taken out too soon, or worn out, leaves a photo that is copied
faithfully and yet stops halfway, or ends with nothing but zeros. Every
format says where its data end: only that is read, a few kilobytes, and
the picture is never decoded. What is not understood is said to be fine:
a format Carnet does not know is no reason to worry anyone. A fault in
the middle of a file is not seen. This module does not import GTK.
"""

from __future__ import annotations

import os
import struct
from pathlib import Path
from typing import BinaryIO

from .media import is_raw
from .video_check import CUT, OK, UNREADABLE

BLOCK = 64 * 1024
MOST_IFDS = 64
MOST_VALUES = 200_000           # strips or tiles of one picture
STRIPS, STRIP_SIZES, SUB_IFDS = 273, 279, 330
TILES, TILE_SIZES = 324, 325
JPEG_START, JPEG_LENGTH = 513, 514
SIZES = {1: 1, 3: 2, 4: 4, 13: 4}       # TIFF types of whole numbers
TEXT = frozenset((9, 10, 13, *range(32, 127)))
LETTERS = {1: 'B', 2: 'H', 4: 'I'}      # the same, for struct
NOT_SAID = 0xFFFFFFFF
TIFFS = {b'II*\0': '<', b'MM\0*': '>', b'IIRO': '<', b'IIRS': '<',
         b'MMOR': '>', b'IIU\0': '<'}


def check(path: Path) -> str:
    """OK, CUT or UNREADABLE. OSError if the file cannot be read."""
    with open(path, 'rb') as handle:
        size = os.fstat(handle.fileno()).st_size
        head = handle.read(108)
        if not size or not any(head) and _empty(handle, 0, size):
            return UNREADABLE
        try:
            whole = _whole(handle, head, size)
        except (struct.error, ValueError, IndexError, OverflowError):
            return OK                   # not understood
        if whole is None:               # nothing known
            if all(byte in TEXT for byte in head) or \
                    head.lstrip(b'\xef\xbb\xbf\r\n\t ')[:1] == b'<':
                return UNREADABLE       # a web page saved as a photo
            return OK if is_raw(path.name) or \
                path.suffix.lower() in ('.tif', '.tiff') else UNREADABLE
        return OK if whole else CUT


def _whole(handle: BinaryIO, head: bytes, size: int) -> bool | None:
    if head[:2] == b'\xff\xd8':
        return _jpeg(handle, size)
    if head[:4] in TIFFS:
        return _tiff(handle, size, TIFFS[head[:4]])
    if head[4:8] == b'ftyp':            # HEIC, AVIF, CR3
        return _boxes(handle, size)
    if head[:16] == b'FUJIFILMCCD-RAW ':
        return _raf(handle, head, size)
    if head[:8] == b'\x89PNG\r\n\x1a\n':
        return _png(handle, size)
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return struct.unpack('<I', head[4:8])[0] + 8 <= size
    return None


def _at(handle: BinaryIO, start: int, length: int) -> bytes:
    handle.seek(start)
    return handle.read(length)


def _empty(handle: BinaryIO, start: int, end: int) -> bool:
    """The last block between these two places holds only zeros."""
    data = _at(handle, max(start, end - BLOCK), min(BLOCK, end - start))
    return bool(data) and not any(data)


def _jpeg(handle: BinaryIO, size: int) -> bool:
    """The end of the picture is somewhere after its beginning: phones
    and some cameras write other things behind it."""
    place = 2
    while True:                         # to the start of the picture
        mark = _at(handle, place, 4)
        if len(mark) < 4:
            return False
        if mark[0] != 0xFF:
            return not _empty(handle, place, size)
        if mark[1] == 0xFF:             # filling
            place += 1
            continue
        if mark[1] == 0xDA:
            break
        place += 2 + struct.unpack('>H', mark[2:])[0]
    end, after = size, b''
    while end > place:                  # mostly found at once
        start = max(place, end - BLOCK)
        data = _at(handle, start, end - start)
        if b'\xff\xd9' in data + after:
            return True
        end, after = start, data[:1]
    return False


def _tiff(handle: BinaryIO, size: int, order: str) -> bool:
    """TIFF and most RAW files: nothing announced is past the end, and the
    largest part (the picture) does not end with zeros."""
    def numbers(kind: int, count: int, value: bytes) -> list[int]:
        each = SIZES.get(kind)
        if each is None or not 0 < count <= MOST_VALUES:
            return []
        if each * count > 4:
            value = _at(handle, struct.unpack(order + 'I', value)[0],
                        each * count)
            if len(value) < each * count:
                raise EOFError
        return list(struct.unpack(f'{order}{count}{LETTERS[each]}',
                                  value[:each * count]))

    pictures: list[list[tuple[int, int]]] = []  # each in parts
    pending = [struct.unpack(order + 'I', _at(handle, 4, 4))[0]]
    seen: set[int] = set()
    try:
        while pending and len(seen) < MOST_IFDS:
            place = pending.pop()
            if not place or place in seen:
                continue
            seen.add(place)
            raw = _at(handle, place, 2)
            if len(raw) < 2:
                return False
            count = struct.unpack(order + 'H', raw)[0]
            rows = _at(handle, place + 2, count * 12 + 4)
            if len(rows) < count * 12:
                return False
            found = {}
            for start in range(0, count * 12, 12):
                tag, kind, many = struct.unpack(
                    order + 'HHI', rows[start:start + 8])
                if tag in (STRIPS, STRIP_SIZES, SUB_IFDS, TILES,
                           TILE_SIZES, JPEG_START, JPEG_LENGTH):
                    found[tag] = numbers(kind, many,
                                         rows[start + 8:start + 12])
            if len(rows) == count * 12 + 4:
                pending.append(struct.unpack(order + 'I', rows[-4:])[0])
            pending.extend(found.get(SUB_IFDS, ()))
            for starts, sizes in ((STRIPS, STRIP_SIZES),
                                  (TILES, TILE_SIZES),
                                  (JPEG_START, JPEG_LENGTH)):
                pictures.append([(a, b) for a, b in zip(
                    found.get(starts, ()), found.get(sizes, ()))
                    if NOT_SAID not in (a, b) and a and b])
    except EOFError:
        return False
    if any(a + b > size for parts in pictures for a, b in parts):
        return False
    largest = max(pictures, default=[],
                  key=lambda parts: sum(b for _a, b in parts))
    if not largest:
        return not _empty(handle, 0, size)
    start, end = min(a for a, _b in largest), max(a + b for a, b in largest)
    return end - start < BLOCK or not _empty(handle, start, end)


def _boxes(handle: BinaryIO, size: int) -> bool:
    """Boxes one after the other, each saying its length."""
    place, picture = 0, (0, 0)
    while place < size:
        head = _at(handle, place, 16)
        if len(head) < 8:
            break
        length, kind = struct.unpack('>I4s', head[:8])
        if length == 1:
            length = struct.unpack('>Q', head[8:16])[0]
        elif length == 0:               # to the end of the file
            if not any(kind):
                return picture[1] > 0
            length = size - place
        if length < 8:
            break
        if place + length > size:
            return False
        if kind == b'mdat' and length > picture[1]:
            picture = (place, length)
        place += length
    start, length = picture
    return length < BLOCK or not _empty(handle, start, start + length)


def _raf(handle: BinaryIO, head: bytes, size: int) -> bool:
    """Fujifilm: where its preview, its description and its picture are."""
    if len(head) < 108:
        return False
    said = struct.unpack('>6I', head[84:108])
    parts = [(a, b) for a, b in zip(said[::2], said[1::2]) if a and b]
    if any(start + length > size for start, length in parts):
        return False
    if not parts:
        return True
    start, length = max(parts, key=lambda p: p[1])
    return length < BLOCK or not _empty(handle, start, start + length)


def _png(handle: BinaryIO, size: int) -> bool:
    place = 8
    while place + 12 <= size:
        length, kind = struct.unpack('>I4s', _at(handle, place, 8))
        if kind == b'IEND':
            return True
        place += 12 + length
    return False
