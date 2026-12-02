# covers.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Project cover images: import, display and the placeholder icon."""

from __future__ import annotations

import re
from pathlib import Path

from gi.repository import Adw, Gdk, GdkPixbuf, GLib, Gtk

from . import exif
from .db import Database

# One icon for every project without a cover (a pen on paper). Changing
# this single constant restyles the placeholder everywhere.
PLACEHOLDER_ICON = 'document-edit-symbolic'
MAX_SIDE = 960   # covers are stored downscaled: they are only thumbnails
JPEG_QUALITY = '85'   # about 100-200 KB for a 960 px photo


def import_cover(db: Database, source: str | Path) -> str:
    """Store a downscaled copy of `source` in the covers folder.

    Opaque images are stored as JPEG, others as PNG, at most MAX_SIDE
    pixels wide or high. Returns the path of the copy. Raises GLib.Error
    if the file is not an image that can be read, and OSError if the
    copy cannot be written.
    """
    source = str(source)
    try:
        pixbuf = _load_with_pixbuf(source)
    except GLib.Error:
        # GdkPixbuf decodes through glycin, which runs its decoders in a
        # sandbox that may be unavailable (as under `flatpak build`).
        # GTK reads JPEG, PNG and TIFF on its own.
        pixbuf = _load_with_gtk(source)
    return _save(db, pixbuf)


def _load_with_pixbuf(source: str) -> GdkPixbuf.Pixbuf:
    info = GdkPixbuf.Pixbuf.get_file_info(source)
    if info is None or info[0] is None:
        raise GLib.Error('unsupported image format')
    _format, width, height = info
    if max(width, height) > MAX_SIDE:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
            source, MAX_SIDE, MAX_SIDE, True)
    else:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file(source)
    # Cameras store the rotation in the EXIF data rather than the pixels.
    return pixbuf.apply_embedded_orientation() or pixbuf


def _load_with_gtk(source: str) -> GdkPixbuf.Pixbuf:
    texture = Gdk.Texture.new_from_filename(source)
    has_alpha = re.search(r'A\d', texture.get_format().value_name) is not None
    downloader = Gdk.TextureDownloader.new(texture)
    downloader.set_format(Gdk.MemoryFormat.R8G8B8A8 if has_alpha
                          else Gdk.MemoryFormat.R8G8B8)
    data, stride = downloader.download_bytes()
    pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
        data, GdkPixbuf.Colorspace.RGB, has_alpha, 8,
        texture.get_width(), texture.get_height(), stride)
    width, height = pixbuf.get_width(), pixbuf.get_height()
    if max(width, height) > MAX_SIDE:
        ratio = MAX_SIDE / max(width, height)
        pixbuf = pixbuf.scale_simple(
            max(1, round(width * ratio)), max(1, round(height * ratio)),
            GdkPixbuf.InterpType.BILINEAR)
    return _orient(pixbuf, exif.orientation(source))


def _orient(pixbuf: GdkPixbuf.Pixbuf, orientation: int) -> GdkPixbuf.Pixbuf:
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


def _save(db: Database, pixbuf: GdkPixbuf.Pixbuf) -> str:
    """Write the cover as JPEG, or as PNG when it has transparency.

    GdkPixbuf's JPEG encoder also goes through glycin; when it fails, the
    cover is written as PNG by GTK instead (larger, but always works).
    """
    if not pixbuf.get_has_alpha():
        target = db.new_cover_path('.jpg')
        try:
            pixbuf.savev(str(target), 'jpeg', ['quality'], [JPEG_QUALITY])
            return str(target)
        except GLib.Error:
            target.unlink(missing_ok=True)
    target = db.new_cover_path('.png')
    texture = Gdk.MemoryTexture.new(
        pixbuf.get_width(), pixbuf.get_height(),
        Gdk.MemoryFormat.R8G8B8A8 if pixbuf.get_has_alpha()
        else Gdk.MemoryFormat.R8G8B8,
        pixbuf.read_pixel_bytes(), pixbuf.get_rowstride())
    if not texture.save_to_png(str(target)):
        target.unlink(missing_ok=True)
        raise OSError(f'cannot write {target}')
    return str(target)


def load_texture(path: str | Path | None) -> Gdk.Texture | None:
    """The cover as a texture, or None if there is none or it is broken."""
    if not path:
        return None
    try:
        return Gdk.Texture.new_from_filename(str(path))
    except GLib.Error:
        return None


def set_avatar_cover(avatar: Adw.Avatar, path: str | Path | None) -> None:
    """Show the cover in an avatar, or the placeholder icon."""
    avatar.set_show_initials(False)
    avatar.set_icon_name(PLACEHOLDER_ICON)
    avatar.set_custom_image(load_texture(path))


class CoverArt(Gtk.Widget):
    """A cover picture of a fixed height, or the placeholder icon.

    The height is exact whatever the image: the picture is cropped to fill
    the width (like CSS `object-fit: cover`), so tiles line up.
    """

    __gtype_name__ = 'CarnetCoverArt'

    def __init__(self, height: int = 120, **kwargs):
        classes = ['cover-art', *kwargs.pop('css_classes', [])]
        super().__init__(css_classes=classes,
                         overflow=Gtk.Overflow.HIDDEN, **kwargs)
        self._height = height
        self._picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER,
                                    can_shrink=True, visible=False)
        self._icon = Gtk.Image(icon_name=PLACEHOLDER_ICON,
                               halign=Gtk.Align.CENTER,
                               valign=Gtk.Align.CENTER)
        self._overlay = Gtk.Overlay(child=self._picture)
        self._overlay.add_overlay(self._icon)
        self._overlay.set_parent(self)
        self.set_height(height)

    def do_dispose(self) -> None:
        if self._overlay.get_parent() is self:
            self._overlay.unparent()
        super().do_dispose()

    def do_measure(self, orientation: Gtk.Orientation,
                   for_size: int) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.VERTICAL:
            return self._height, self._height, -1, -1
        minimum, _natural, _base, _nat_base = self._overlay.measure(
            orientation, self._height)
        return minimum, minimum, -1, -1

    def do_size_allocate(self, width: int, height: int,
                         baseline: int) -> None:
        self._overlay.allocate(width, height, baseline, None)

    def set_height(self, height: int) -> None:
        self._height = height
        self._icon.set_pixel_size(max(24, min(64, height // 2)))
        self.queue_resize()

    def set_cover(self, path: str | Path | None) -> None:
        texture = load_texture(path)
        self._picture.set_paintable(texture)
        self._picture.set_visible(texture is not None)
        self._icon.set_visible(texture is None)
