# images.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Reading, downscaling and saving images (covers and thumbnails).

GdkPixbuf decodes through glycin, which runs its decoders in a sandbox
that may be unavailable (in some containers): GTK, which reads JPEG,
PNG and TIFF on its own, takes over when it fails. The JPEGs of cameras
go to GTK first: libjpeg reads them in half the time, without a sandbox to
start. These functions may be called from worker threads.

Photos are given in sRGB: glycin applies the colour profile of the files
that have one, `colours` converts those of cameras set to Adobe RGB.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import gi

gi.require_version('Gdk', '4.0')
gi.require_version('GdkPixbuf', '2.0')

from gi.repository import Gdk, GdkPixbuf, GLib  # noqa: E402

from . import colours, exif  # noqa: E402

JPEG_QUALITY = '85'
STRIPS = 4                      # a picture is downscaled in as many threads
_scalers = ThreadPoolExecutor(STRIPS, thread_name_prefix='scale')


def _fit(pixbuf: GdkPixbuf.Pixbuf, max_side: int) -> GdkPixbuf.Pixbuf:
    width, height = pixbuf.get_width(), pixbuf.get_height()
    if max(width, height) <= max_side:
        return pixbuf
    ratio = max_side / max(width, height)
    new_width = max(1, round(width * ratio))
    new_height = max(1, round(height * ratio))
    scaled = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB,
                                  pixbuf.get_has_alpha(), 8,
                                  new_width, new_height)
    if scaled is None:
        raise GLib.Error('not enough memory')

    def strip(number: int) -> None:
        # The very pixels scale_simple gives, a band at a time.
        top = new_height * number // STRIPS
        bottom = new_height * (number + 1) // STRIPS
        if bottom > top:
            pixbuf.scale(scaled, 0, top, new_width, bottom - top, 0, 0,
                         new_width / width, new_height / height,
                         GdkPixbuf.InterpType.BILINEAR)

    list(_scalers.map(strip, range(STRIPS)))
    return scaled


def orient(pixbuf: GdkPixbuf.Pixbuf, orientation: int) -> GdkPixbuf.Pixbuf:
    """Apply an EXIF orientation, as GdkPixbuf does for its own loads."""
    rotation = GdkPixbuf.PixbufRotation
    if orientation in (5, 6, 7):
        pixbuf = pixbuf.rotate_simple(rotation.CLOCKWISE)
    elif orientation == 8:
        pixbuf = pixbuf.rotate_simple(rotation.COUNTERCLOCKWISE)
    elif orientation == 3:
        pixbuf = pixbuf.rotate_simple(rotation.UPSIDEDOWN)
    if orientation in (2, 5):
        pixbuf = pixbuf.flip(True)
    elif orientation in (4, 7):
        pixbuf = pixbuf.flip(False)
    return pixbuf


def _pixbuf_of_texture(texture: Gdk.Texture) -> GdkPixbuf.Pixbuf:
    has_alpha = re.search(r'A\d', texture.get_format().value_name) is not None
    downloader = Gdk.TextureDownloader.new(texture)
    downloader.set_format(Gdk.MemoryFormat.R8G8B8A8 if has_alpha
                          else Gdk.MemoryFormat.R8G8B8)
    data, stride = downloader.download_bytes()
    return GdkPixbuf.Pixbuf.new_from_bytes(
        data, GdkPixbuf.Colorspace.RGB, has_alpha, 8,
        texture.get_width(), texture.get_height(), stride)


def _is_plain_jpeg(data: bytes) -> bool:
    """Whether GTK reads this image as well as glycin: a JPEG in 8-bit
    colours, without a colour profile (which only glycin applies)."""
    if data[:2] != b'\xff\xd8':
        return False
    position = 2
    while position + 10 <= len(data) and data[position] == 0xFF:
        marker = data[position + 1]
        if marker == 0xFF:               # fill byte
            position += 1
            continue
        if marker in (0xC0, 0xC1, 0xC2):        # the frame: its format
            return data[position + 4] == 8 and data[position + 9] == 3
        if marker == 0xE2 and \
                data[position + 4:position + 16] == b'ICC_PROFILE\0':
            return False
        if marker in (0xD9, 0xDA):
            return False
        position += 2 + int.from_bytes(data[position + 2:position + 4],
                                       'big')
    return False


def _plain_jpeg(data: bytes) -> GdkPixbuf.Pixbuf | None:
    """The pixels of a camera's JPEG; None: to be read by glycin."""
    if not _is_plain_jpeg(data):
        return None
    try:
        return _pixbuf_of_texture(
            Gdk.Texture.new_from_bytes(GLib.Bytes.new(data)))
    except GLib.Error:
        return None


def load_scaled(source: str, max_side: int) -> GdkPixbuf.Pixbuf:
    """An image file, upright, at most `max_side` pixels wide or high.

    Raises GLib.Error if it cannot be read.
    """
    try:
        with open(source, 'rb') as handle:
            data = handle.read(2)
            if data == b'\xff\xd8':
                data += handle.read()
    except OSError:
        data = b''                      # said by GdkPixbuf below
    pixbuf = _plain_jpeg(data)
    if pixbuf is not None:
        return orient(_photo_colours(_fit(pixbuf, max_side), source),
                      exif.orientation(source))
    try:
        info = GdkPixbuf.Pixbuf.get_file_info(source)
        if info is None or info[0] is None:
            raise GLib.Error('unsupported image format')
        _format, width, height = info
        if max(width, height) > max_side:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                source, max_side, max_side, True)
        else:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(source)
        return pixbuf.apply_embedded_orientation() or pixbuf
    except GLib.Error:
        texture = Gdk.Texture.new_from_filename(source)
        pixbuf = _fit(_pixbuf_of_texture(texture), max_side)
        return orient(pixbuf, exif.orientation(source))


def load_scaled_bytes(data: bytes, max_side: int,
                      orientation: int = 1) -> GdkPixbuf.Pixbuf:
    """An image in memory (a RAW file's JPEG preview), like load_scaled."""
    pixbuf = _plain_jpeg(data)
    if pixbuf is not None:
        return orient(_fit(pixbuf, max_side), orientation)
    try:
        loader = GdkPixbuf.PixbufLoader()
        loader.write(data)
        loader.close()
        pixbuf = loader.get_pixbuf()
        if pixbuf is None:
            raise GLib.Error('no image')
    except GLib.Error:
        pixbuf = _pixbuf_of_texture(
            Gdk.Texture.new_from_bytes(GLib.Bytes.new(data)))
    return orient(_fit(pixbuf, max_side), orientation)


def _photo_colours(pixbuf: GdkPixbuf.Pixbuf,
                   source: str | Path) -> GdkPixbuf.Pixbuf:
    """The pixels of a photo without a profile, in sRGB."""
    if pixbuf.get_has_alpha() or not exif.is_adobe_rgb(source):
        return pixbuf
    width, height = pixbuf.get_width(), pixbuf.get_height()
    stride = pixbuf.get_rowstride()
    converted = colours.adobe_to_srgb(
        pixbuf.read_pixel_bytes().get_data(), width, height, stride,
        STRIPS, _scalers.map)
    if converted is None:
        return pixbuf
    return GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(converted), GdkPixbuf.Colorspace.RGB, False, 8,
        width, height, stride)


def load_photo(path: str | Path, max_side: int) -> GdkPixbuf.Pixbuf | None:
    """A photo, like load_scaled; for a RAW file, its own JPEG preview
    (None if it has none)."""
    if not exif.is_raw_name(path):
        return load_scaled(str(path), max_side)
    preview = exif.raw_preview(path)
    if preview is None:
        return None
    pixbuf = load_scaled_bytes(preview, max_side)
    if _is_plain_jpeg(preview):         # else glycin saw to its profile
        pixbuf = _photo_colours(pixbuf, path)
    return orient(pixbuf, exif.orientation(path))


def save_image(pixbuf: GdkPixbuf.Pixbuf, target: Path) -> Path:
    """Write `target` + '.jpg' (or '.png' if transparent, or if the JPEG
    encoder fails) and return the path written. Raises OSError."""
    if not pixbuf.get_has_alpha():
        path = target.with_name(target.name + '.jpg')
        try:
            pixbuf.savev(str(path), 'jpeg', ['quality'], [JPEG_QUALITY])
            return path
        except GLib.Error:
            path.unlink(missing_ok=True)
    path = target.with_name(target.name + '.png')
    texture = Gdk.MemoryTexture.new(
        pixbuf.get_width(), pixbuf.get_height(),
        Gdk.MemoryFormat.R8G8B8A8 if pixbuf.get_has_alpha()
        else Gdk.MemoryFormat.R8G8B8,
        pixbuf.read_pixel_bytes(), pixbuf.get_rowstride())
    if not texture.save_to_png(str(path)):
        path.unlink(missing_ok=True)
        raise OSError(f'cannot write {path}')
    return path
