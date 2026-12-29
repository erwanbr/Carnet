# covers.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Project cover images: import, display and the placeholder icon."""

from __future__ import annotations

from pathlib import Path

from gi.repository import Gdk, GLib, Gtk

from . import images
from .db import Database
from .widgets import PhotoThumb

# One icon for every project without a cover (a pen on paper). Changing
# this single constant restyles the placeholder everywhere.
PLACEHOLDER_ICON = 'document-edit-symbolic'
MAX_SIDE = 960   # covers are stored downscaled: they are only thumbnails


def import_cover(db: Database, source: str | Path) -> str:
    """Store a downscaled copy of `source` in the covers folder.

    Opaque images are stored as JPEG, others as PNG, at most MAX_SIDE
    pixels wide or high. Returns the path of the copy. Raises GLib.Error
    if the file is not an image that can be read, and OSError if the
    copy cannot be written.
    """
    pixbuf = images.load_scaled(str(source), MAX_SIDE)
    target = db.new_cover_path('')
    return str(images.save_image(pixbuf, target))


def load_texture(path: str | Path | None) -> Gdk.Texture | None:
    """The cover as a texture, or None if there is none or it is broken."""
    if not path:
        return None
    try:
        return Gdk.Texture.new_from_filename(str(path))
    except GLib.Error:
        return None


def small_cover(path: str | Path | None) -> Gtk.Widget:
    """The cover, whole, at the start of a row, or the placeholder
    icon; as wide for every row."""
    texture = load_texture(path)
    if texture is None:
        inside = Gtk.Image(icon_name=PLACEHOLDER_ICON, pixel_size=24)
    else:
        inside = Gtk.Box(overflow=Gtk.Overflow.HIDDEN,
                         css_classes=['near-thumb'])
        inside.append(PhotoThumb(36, texture, widest=54))
    inside.set_halign(Gtk.Align.CENTER)
    inside.set_valign(Gtk.Align.CENTER)
    inside.set_hexpand(True)
    place = Gtk.Box(width_request=54, height_request=36, hexpand=False,
                    valign=Gtk.Align.CENTER)
    place.append(inside)
    return place


class CoverArt(Gtk.Widget):
    """A cover picture, whole, or the placeholder icon.

    The height is `height`, or that of a 3:2 photo as wide as the room,
    whatever the image, so that tiles line up; a picture of another
    shape is between bars.
    """

    __gtype_name__ = 'CarnetCoverArt'

    def __init__(self, height: int | None = None, **kwargs):
        classes = ['cover-art', *kwargs.pop('css_classes', [])]
        super().__init__(css_classes=classes,
                         overflow=Gtk.Overflow.HIDDEN, **kwargs)
        self._height = height
        self._picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN,
                                    can_shrink=True, visible=False)
        self._icon = Gtk.Image(icon_name=PLACEHOLDER_ICON,
                               halign=Gtk.Align.CENTER,
                               valign=Gtk.Align.CENTER)
        self._overlay = Gtk.Overlay(child=self._picture)
        self._overlay.add_overlay(self._icon)
        self._overlay.set_parent(self)
        self._icon.set_pixel_size(64)

    def do_dispose(self) -> None:
        if self._overlay.get_parent() is self:
            self._overlay.unparent()
        super().do_dispose()

    def do_measure(self, orientation: Gtk.Orientation,
                   for_size: int) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.VERTICAL:
            height = self._height or max(64, round(for_size * 2 / 3))
            return height, height, -1, -1
        return 64, 64, -1, -1

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_size_allocate(self, width: int, height: int,
                         baseline: int) -> None:
        self._overlay.allocate(width, height, baseline, None)

    def set_cover(self, path: str | Path | None) -> None:
        texture = load_texture(path)
        self._picture.set_paintable(texture)
        self._picture.set_visible(texture is not None)
        self._icon.set_visible(texture is None)
