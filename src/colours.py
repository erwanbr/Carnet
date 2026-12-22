# colours.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The colours of photos taken in Adobe RGB, brought to those of the screen.

Cameras set to Adobe RGB write no profile in their files, only a word in
the EXIF data (see `exif.is_adobe_rgb`): shown as they are, their colours
look dull. LittleCMS converts them to sRGB, in which Carnet shows its
pictures; the greens beyond sRGB become the nearest it has. Files with a
profile are converted by glycin, which reads them (see `images`). Without
the library, photos are shown unconverted. The files are never changed.
This module does not import GTK; it can be used from any thread.
"""

from __future__ import annotations

import ctypes
import functools
from collections.abc import Callable
from ctypes import c_double, c_uint32, c_void_p

_RGB_8 = (4 << 16) | (3 << 3) | 1       # TYPE_RGB_8 of lcms2.h
_RELATIVE = 1                           # relative colorimetric
_NO_CACHE = 0x0040                      # one transform, several threads
_GAMMA = 563 / 256                      # Adobe RGB (1998)


class _Chromaticity(ctypes.Structure):
    _fields_ = [('x', c_double), ('y', c_double), ('Y', c_double)]


class _Primaries(ctypes.Structure):
    _fields_ = [('red', _Chromaticity), ('green', _Chromaticity),
                ('blue', _Chromaticity)]


@functools.lru_cache(maxsize=1)
def _library():
    try:
        lcms = ctypes.CDLL('liblcms2.so.2')
        for name, result, arguments in (
                ('cmsBuildGamma', c_void_p, [c_void_p, c_double]),
                ('cmsCreateRGBProfile', c_void_p, [
                    ctypes.POINTER(_Chromaticity),
                    ctypes.POINTER(_Primaries), ctypes.POINTER(c_void_p)]),
                ('cmsCreate_sRGBProfile', c_void_p, []),
                ('cmsCreateTransform', c_void_p, [
                    c_void_p, c_uint32, c_void_p, c_uint32, c_uint32,
                    c_uint32]),
                ('cmsDoTransformLineStride', None, [
                    c_void_p, c_void_p, c_void_p] + [c_uint32] * 6)):
            function = getattr(lcms, name)
            function.restype = result
            function.argtypes = arguments
    except (OSError, AttributeError):
        return None
    return lcms


def adobe_profile() -> int | None:
    """The LittleCMS profile of Adobe RGB (1998)."""
    lcms = _library()
    if lcms is None:
        return None
    curve = lcms.cmsBuildGamma(None, _GAMMA)
    return lcms.cmsCreateRGBProfile(
        _Chromaticity(0.3127, 0.3290, 1),
        _Primaries(_Chromaticity(0.64, 0.33, 1),
                   _Chromaticity(0.21, 0.71, 1),
                   _Chromaticity(0.15, 0.06, 1)),
        (c_void_p * 3)(curve, curve, curve))


@functools.lru_cache(maxsize=1)
def _adobe_to_srgb() -> int | None:
    profile = adobe_profile()
    if not profile:
        return None
    lcms = _library()
    return lcms.cmsCreateTransform(
        profile, _RGB_8, lcms.cmsCreate_sRGBProfile(), _RGB_8, _RELATIVE,
        _NO_CACHE)


def adobe_to_srgb(pixels: bytes, width: int, height: int, stride: int,
                  bands: int = 1, run: Callable = map) -> bytes | None:
    """Adobe RGB pixels (8 bits, no alpha) in sRGB, in rows of `stride`
    bytes too; None without LittleCMS. `run` (as map) does the bands."""
    transform = _adobe_to_srgb()
    if not transform or len(pixels) < stride * (height - 1) + width * 3:
        return None
    convert = _library().cmsDoTransformLineStride
    result = ctypes.create_string_buffer(stride * height)
    source = ctypes.cast(ctypes.c_char_p(pixels), c_void_p).value
    target = ctypes.addressof(result)

    def band(number: int) -> None:
        top = height * number // bands
        lines = height * (number + 1) // bands - top
        if lines:
            convert(transform, source + top * stride, target + top * stride,
                    width, lines, stride, stride, 0, 0)

    list(run(band, range(bands)))
    return result.raw
