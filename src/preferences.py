# preferences.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The preferences dialog."""

from __future__ import annotations

from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk


def _folder_size(folder: Path) -> int:
    total = 0
    for path in folder.rglob('*'):
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            pass
    return total


class PreferencesDialog(Adw.PreferencesDialog):
    """Application preferences; for now, where Carnet keeps its data."""

    def __init__(self, data_dir: Path | None, **kwargs):
        super().__init__(search_enabled=False, **kwargs)
        self._data_dir = data_dir

        page = Adw.PreferencesPage(title=_('General'),
                                   icon_name='preferences-system-symbolic')
        data = Adw.PreferencesGroup(
            title=_('Data'),
            description=_('The database, the cover images and the files of '
                          'the projects. Photos and videos stay in the '
                          'folders you choose for each project.'))
        folder_row = Adw.ActionRow(
            title=_('Data Folder'), use_markup=False,
            subtitle=str(data_dir) if data_dir else _('In memory only'),
            subtitle_selectable=True, css_classes=['property'])
        if data_dir is not None:
            open_button = Gtk.Button(icon_name='folder-open-symbolic',
                                     valign=Gtk.Align.CENTER,
                                     tooltip_text=_('Open the Folder'),
                                     css_classes=['flat'])
            open_button.connect('clicked', lambda _btn: self._open_folder())
            folder_row.add_suffix(open_button)
        data.add(folder_row)
        if data_dir is not None and data_dir.is_dir():
            data.add(Adw.ActionRow(
                title=_('Space Used'), css_classes=['property'],
                subtitle=GLib.format_size(_folder_size(data_dir))))
        page.add(data)
        self.add(page)

    def _open_folder(self) -> None:
        launcher = Gtk.FileLauncher.new(
            Gio.File.new_for_path(str(self._data_dir)))
        launcher.launch(self.get_root(), None, None)
