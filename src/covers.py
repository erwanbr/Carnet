# covers.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Project cover images: import, display and the placeholder icon."""

from __future__ import annotations

from pathlib import Path

from gi.repository import Adw, Gdk, GdkPixbuf, GLib, Gtk

from .db import Database

# One icon for every project without a cover (a pen on paper). Changing
# this single constant restyles the placeholder everywhere.
PLACEHOLDER_ICON = 'document-edit-symbolic'
MAX_SIDE = 960   # covers are stored downscaled: they are only thumbnails


def import_cover(db: Database, source: str | Path) -> str:
    """Store a downscaled copy of `source` in the covers folder.

    Returns the path of the copy. Raises GLib.Error if the file is not an
    image GdkPixbuf can read, and OSError if it cannot be written.
    """
    info = GdkPixbuf.Pixbuf.get_file_info(str(source))
    if info is None or info[0] is None:
        raise GLib.Error('unsupported image format')
    _format, width, height = info
    if max(width, height) > MAX_SIDE:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
            str(source), MAX_SIDE, MAX_SIDE, True)
    else:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(source))
    # Cameras store the rotation in the EXIF data rather than the pixels.
    pixbuf = pixbuf.apply_embedded_orientation() or pixbuf

    if pixbuf.get_has_alpha():
        target = db.new_cover_path('.png')
        pixbuf.savev(str(target), 'png', [], [])
    else:
        target = db.new_cover_path('.jpg')
        pixbuf.savev(str(target), 'jpeg', ['quality'], ['90'])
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


class CoverArt(Adw.Bin):
    """A cover picture of a given height, or the placeholder icon."""

    __gtype_name__ = 'CarnetCoverArt'

    def __init__(self, height: int = 120, **kwargs):
        classes = ['cover-art', *kwargs.pop('css_classes', [])]
        super().__init__(css_classes=classes,
                         overflow=Gtk.Overflow.HIDDEN, **kwargs)
        self._picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER,
                                    can_shrink=True, visible=False)
        self._icon = Gtk.Image(icon_name=PLACEHOLDER_ICON,
                               halign=Gtk.Align.CENTER,
                               valign=Gtk.Align.CENTER)
        overlay = Gtk.Overlay(child=self._picture)
        overlay.add_overlay(self._icon)
        self.set_child(overlay)
        self.set_height(height)

    def set_height(self, height: int) -> None:
        self.set_size_request(-1, height)
        self._icon.set_pixel_size(max(24, min(64, height // 2)))

    def set_cover(self, path: str | Path | None) -> None:
        texture = load_texture(path)
        self._picture.set_paintable(texture)
        self._picture.set_visible(texture is not None)
        self._icon.set_visible(texture is None)
