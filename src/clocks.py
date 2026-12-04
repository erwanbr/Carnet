# clocks.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The cameras' clocks, set right by a QR code.

Carnet shows the exact time as a QR code (and in figures); each camera,
drone or phone photographs the screen; Carnet reads the QR code in that
photo (zbar, through GStreamer) and compares it with the time the
camera wrote: what the camera's clock is off by. That offset is made of
the clock's drift (seconds, minutes) and, maybe, of whole hours (the
camera kept the time zone of home, or of the place): the drift is
corrected by default, the hours only if asked. The QR code is drawn
from libqrencode. This module does not import GTK.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

PREFIX = 'CARNET-CLOCK '
HOUR = 3600


class ClockError(Exception):
    pass


def payload(now: datetime) -> str:
    """What the QR code says: the time in UTC, to the millisecond."""
    now = now.astimezone(timezone.utc)
    return PREFIX + now.strftime('%Y-%m-%dT%H:%M:%S.') + \
        f'{now.microsecond // 1000:03d}Z'


def parse(text: str) -> datetime | None:
    if not text.startswith(PREFIX):
        return None
    try:
        return datetime.fromisoformat(text[len(PREFIX):].replace(
            'Z', '+00:00'))
    except ValueError:
        return None


# -- drawing the QR code ------------------------------------------------------

class _QRcode(ctypes.Structure):
    _fields_ = [('version', ctypes.c_int), ('width', ctypes.c_int),
                ('data', ctypes.POINTER(ctypes.c_ubyte))]


_LIB = None


def _library():
    global _LIB
    if _LIB is None:
        name = ctypes.util.find_library('qrencode')
        if name is None:
            raise ClockError('libqrencode is not installed')
        lib = ctypes.CDLL(name)
        lib.QRcode_encodeString.restype = ctypes.POINTER(_QRcode)
        lib.QRcode_encodeString.argtypes = [
            ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int]
        lib.QRcode_free.argtypes = [ctypes.POINTER(_QRcode)]
        _LIB = lib
    return _LIB


def matrix(text: str) -> list[list[bool]]:
    """The QR code's modules, row by row (True: dark)."""
    lib = _library()
    # Version chosen by the library, level M, 8-bit, case sensitive.
    code = lib.QRcode_encodeString(text.encode(), 0, 1, 2, 1)
    if not code:
        raise ClockError('the QR code could not be made')
    try:
        width = code.contents.width
        data = code.contents.data
        return [[bool(data[y * width + x] & 1) for x in range(width)]
                for y in range(width)]
    finally:
        lib.QRcode_free(code)


# -- reading it in a photo ----------------------------------------------------

def read_codes(path: Path, raw: bool = False) -> list[str]:
    """The QR codes (and barcodes) in a photo; a RAW file is read
    through its own JPEG."""
    import gi
    gi.require_version('Gst', '1.0')
    from gi.repository import Gst
    if not Gst.is_initialized():
        Gst.init(None)
    temporary = None
    if raw:
        from . import exif
        preview = exif.raw_preview(path)
        if preview is None:
            return []
        temporary = tempfile.NamedTemporaryFile(suffix='.jpg',
                                                delete=False)
        temporary.write(preview)
        temporary.close()
        path = Path(temporary.name)
    try:
        pipeline = Gst.parse_launch(
            'filesrc name=src ! decodebin ! videoconvert ! '
            'zbar ! fakesink')
    except Exception as error:  # noqa: BLE001 - GLib.Error, no zbar
        raise ClockError(str(error)) from error
    pipeline.get_by_name('src').set_property('location', str(path))
    found = []
    bus = pipeline.get_bus()
    pipeline.set_state(Gst.State.PLAYING)
    try:
        while True:
            message = bus.timed_pop_filtered(
                30 * Gst.SECOND, Gst.MessageType.ELEMENT |
                Gst.MessageType.EOS | Gst.MessageType.ERROR)
            if message is None or message.type != Gst.MessageType.ELEMENT:
                break
            structure = message.get_structure()
            if structure is not None and structure.get_name() == 'barcode':
                symbol = structure.get_value('symbol')
                if symbol and symbol not in found:
                    found.append(symbol)
    finally:
        pipeline.set_state(Gst.State.NULL)
        if temporary is not None:
            Path(temporary.name).unlink(missing_ok=True)
    return found


@dataclass
class Offset:
    """What a camera's clock is off by (positive: ahead)."""

    seconds: float

    @property
    def hours(self) -> int:
        """Whole hours of it (a time zone), when more than half an hour."""
        if abs(self.seconds) < HOUR / 2:
            return 0
        return round(self.seconds / HOUR)

    @property
    def drift(self) -> float:
        """The clock's own error, without the whole hours."""
        return self.seconds - self.hours * HOUR


def measure(camera_time: str, shown: datetime,
            zone=None) -> Offset:
    """The camera wrote `camera_time` (its own clock, no zone) when the
    screen showed `shown`: compared in the computer's local time (or
    `zone`)."""
    taken = datetime.fromisoformat(camera_time)
    true = shown.astimezone(zone).replace(tzinfo=None)
    return Offset((taken - true).total_seconds())


def corrected(camera_time: str, seconds: float) -> str:
    """A time of the camera set right by removing what it is off by."""
    moment = datetime.fromisoformat(camera_time) - timedelta(
        seconds=round(seconds))
    return moment.strftime('%Y-%m-%dT%H:%M:%S')
