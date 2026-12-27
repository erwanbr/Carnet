# opening.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Which application opens the media: one choice per kind of file.

The choices are this computer's settings ('open_with_<kind>'): '' for
the system's default application, ASK to choose each time in the
system's chooser, or the id of an installed application (a .desktop
file).
"""

from __future__ import annotations

from gettext import gettext as _
from pathlib import Path

from gi.repository import Gio, GLib, Gtk

from .db import AUDIO, PHOTO, VIDEO
from .media import is_raw

ASK = '@ask'
RAW = 'raw'
# kind -> MIME types of the files it covers (to list the applications).
KINDS = {
    PHOTO: ('image/jpeg', 'image/png', 'image/tiff', 'image/heif',
            'image/webp'),
    RAW: ('image/x-nikon-nef', 'image/x-sony-arw', 'image/x-canon-cr2',
          'image/x-canon-cr3', 'image/x-adobe-dng', 'image/x-fuji-raf',
          'image/x-olympus-orf', 'image/x-panasonic-rw2',
          'image/x-pentax-pef'),
    VIDEO: ('video/mp4', 'video/quicktime', 'video/x-msvideo',
            'video/x-matroska'),
    AUDIO: ('audio/x-wav', 'audio/mpeg', 'audio/mp4', 'audio/flac'),
}


def kind_title(kind: str) -> str:
    return {PHOTO: _('Photos (JPEG…)'), RAW: _('RAW photos'),
            VIDEO: _('Videos'), AUDIO: _('Sounds')}[kind]


def kind_of_media(media) -> str:
    if media.kind == PHOTO and is_raw(media.rel_path):
        return RAW
    return media.kind


def applications(kind: str) -> list[Gio.AppInfo]:
    """The installed applications that open this kind of file."""
    found: dict[str, Gio.AppInfo] = {}
    for mime in KINDS[kind]:
        for info in Gio.AppInfo.get_all_for_type(mime):
            if info.should_show() and info.get_id():
                found.setdefault(info.get_id(), info)
    return sorted(found.values(), key=lambda info: info.get_name().lower())


def other_applications(kind: str) -> list[Gio.AppInfo]:
    """The other installed applications (some, such as RapidRAW, do not
    say which files they open)."""
    known = {info.get_id() for info in applications(kind)}
    found = [info for info in Gio.AppInfo.get_all()
             if info.should_show() and info.get_id()
             and info.get_id() not in known]
    return sorted(found, key=lambda info: info.get_name().lower())


def open_with_menu(kind: str, chosen: str, action: str) -> Gio.Menu:
    """The applications a media can be opened with, then the system's
    chooser. `chosen`: the one of the Preferences, listed even when it
    does not say it opens these files. `action` receives the choice."""
    infos = applications(kind)
    if chosen and chosen not in [info.get_id() for info in infos]:
        infos = [info for info in other_applications(kind)
                 if info.get_id() == chosen] + infos
    named, asked = Gio.Menu(), Gio.Menu()
    choices = [(named, info.get_name().replace('_', '__'), info.get_id())
               for info in infos]
    for part, label, choice in choices + [
            (asked, _('Another application…'), ASK)]:
        entry = Gio.MenuItem.new(label, None)
        entry.set_action_and_target_value(action,
                                          GLib.Variant('s', choice))
        part.append_item(entry)
    menu = Gio.Menu()
    if infos:
        menu.append_section(None, named)
    menu.append_section(None, asked)
    return menu


def _with_file(info: Gio.AppInfo) -> Gio.AppInfo:
    """An application whose command line does not take a file (RapidRAW):
    the file is given as its argument all the same."""
    line = info.get_commandline() or ''
    if any(code in line for code in ('%f', '%F', '%u', '%U')):
        return info
    try:
        return Gio.AppInfo.create_from_commandline(
            line, info.get_name(), Gio.AppInfoCreateFlags.NONE)  # adds %f
    except GLib.Error:
        return info


def default_application(kind: str) -> Gio.AppInfo | None:
    info = Gio.AppInfo.get_default_for_type(KINDS[kind][0], False)
    return info


def open_media(window: Gtk.Window, path: Path, kind: str,
               choice: str) -> None:
    """Open a media file with the application chosen for its kind (or
    the default one for its type, launched directly: no chooser)."""
    file = Gio.File.new_for_path(str(path))
    info = None
    if choice and choice != ASK:
        try:
            info = Gio.DesktopAppInfo.new(choice)
        except TypeError:
            info = None
    elif not choice:
        content_type, _uncertain = Gio.content_type_guess(str(path), None)
        info = Gio.AppInfo.get_default_for_type(content_type, False)
    if info is not None:
        context = window.get_display().get_app_launch_context()
        try:
            _with_file(info).launch([file], context)
            return
        except GLib.Error:
            pass            # gone, or broken: the system's way then
    launcher = Gtk.FileLauncher.new(file)
    launcher.set_always_ask(choice == ASK)
    launcher.launch(window, None, None)
