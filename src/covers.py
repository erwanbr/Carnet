# covers.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Project cover images: import, display and the placeholder icon."""

from __future__ import annotations

from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk

from . import images
from .db import Database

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
