# images.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Reading, downscaling and saving images (covers and thumbnails).

GdkPixbuf decodes through glycin, which runs its decoders in a sandbox
that may be unavailable (as under `flatpak build`): GTK, which reads JPEG,
PNG and TIFF on its own, takes over when it fails. These functions may be
called from worker threads.
"""

from __future__ import annotations

import re
from pathlib import Path

import gi

gi.require_version('Gdk', '4.0')
gi.require_version('GdkPixbuf', '2.0')

from gi.repository import Gdk, GdkPixbuf, GLib  # noqa: E402

from . import exif  # noqa: E402

JPEG_QUALITY = '85'


def _fit(pixbuf: GdkPixbuf.Pixbuf, max_side: int) -> GdkPixbuf.Pixbuf:
    width, height = pixbuf.get_width(), pixbuf.get_height()
    if max(width, height) <= max_side:
        return pixbuf
    ratio = max_side / max(width, height)
    return pixbuf.scale_simple(max(1, round(width * ratio)),
                               max(1, round(height * ratio)),
                               GdkPixbuf.InterpType.BILINEAR)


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


def load_scaled(source: str, max_side: int) -> GdkPixbuf.Pixbuf:
    """An image file, upright, at most `max_side` pixels wide or high.

    Raises GLib.Error if it cannot be read.
    """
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
