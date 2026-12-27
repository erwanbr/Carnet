# found_files.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Files added by hand: copied into the folders of a reportage without
Carnet (from a phone, a recorder, a colleague). None is taken by itself,
since a folder sorted by day also holds photos of other days' lives: they
are shown, to be imported where they are or never offered again in this
reportage."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

from .db import AUDIO, PHOTO, VIDEO
from .media import kind_of, source_key

ICONS = {PHOTO: 'camera-photo-symbolic', VIDEO: 'camera-video-symbolic',
         AUDIO: 'audio-x-generic-symbolic'}


# -- those never offered again --------------------------------------------

def _key(project) -> str:
    return f'files_left:{project.uuid}'


def left_out(db, project) -> set[str]:
    """The `source_key`s of the files not to be offered any more."""
    try:
        found = json.loads(db.get_setting(_key(project)) or '[]')
    except ValueError:
        return set()
    return {k for k in found if isinstance(k, str)} \
        if isinstance(found, list) else set()


def _keys(paths: Iterable[Path]) -> set[str]:
    found = set()
    for path in paths:
        try:
            found.add(source_key(path.name, path.stat().st_size))
        except OSError:
            continue            # gone since
    return found


def leave_out(db, project, paths: Iterable[Path]) -> set[str]:
    """Never offer these files again; what `take_back` needs."""
    new = _keys(paths) - left_out(db, project)
    db.set_setting(_key(project), json.dumps(
        sorted(left_out(db, project) | new)))
    return new


def take_back(db, project, keys: set[str]) -> None:
    db.set_setting(_key(project), json.dumps(
        sorted(left_out(db, project) - keys)))


# -- choosing -------------------------------------------------------------

class FoundFiles(Adw.Dialog):
    """The files found, by folder, all chosen at first."""

    __gtype_name__ = 'CarnetFoundFiles'

    def __init__(self, paths: list[Path],
                 on_import: Callable[[list[Path]], None],
                 on_leave: Callable[[list[Path]], None]):
        super().__init__(title=_('Files added by hand'), content_width=560,
                         content_height=520)
        self._checks: dict[Path, Gtk.CheckButton] = {}
        self._folders: list[tuple[Gtk.CheckButton, list[Path]]] = []
        self._following = False
        group = Adw.PreferencesGroup(description=_(
            'They are in the folders of this reportage, but were not '
            'imported by Carnet. Imported, they stay where they are.'))
        folders: dict[Path, list[Path]] = {}
        for path in sorted(paths):
            folders.setdefault(path.parent, []).append(path)
        for folder, files in folders.items():
            group.add(self._folder_row(folder, files, len(folders) == 1))
        page = Adw.PreferencesPage()
        page.add(group)

        self.leave = Gtk.Button(css_classes=['pill'])
        self.leave.connect('clicked', lambda _b: self._answer(on_leave))
        self.take = Gtk.Button(css_classes=['pill', 'suggested-action'])
        self.take.connect('clicked', lambda _b: self._answer(on_import))
        buttons = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER,
                          margin_top=12, margin_bottom=12)
        buttons.append(self.leave)
        buttons.append(self.take)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        view.add_bottom_bar(buttons)
        self.set_child(view)
        self._show_chosen()

    def _folder_row(self, folder: Path, files: list[Path],
                    alone: bool) -> Adw.ExpanderRow:
        try:
            name = f'~/{folder.relative_to(Path.home())}'
        except ValueError:
            name = str(folder)
        row = Adw.ExpanderRow(
            title=name, use_markup=False, expanded=alone,
            subtitle=ngettext('%d file', '%d files', len(files))
            % len(files))
        every = Gtk.CheckButton(active=True, valign=Gtk.Align.CENTER,
                                tooltip_text=_('All of this folder'))
        every.connect('toggled', self._on_folder, files)
        row.add_prefix(every)
        self._folders.append((every, files))
        for path in files:
            check = Gtk.CheckButton(active=True, valign=Gtk.Align.CENTER)
            check.connect('toggled', lambda _c: self._show_chosen())
            self._checks[path] = check
            try:
                size = GLib.format_size(path.stat().st_size)
            except OSError:
                size = ''
            line = Adw.ActionRow(title=path.name, subtitle=size,
                                 use_markup=False, activatable_widget=check)
            line.add_prefix(check)
            line.add_suffix(Gtk.Image(
                icon_name=ICONS.get(kind_of(path.name), ''),
                css_classes=['dim-label']))
            row.add_row(line)
        return row

    @property
    def chosen(self) -> list[Path]:
        return [path for path, check in self._checks.items()
                if check.get_active()]

    def _on_folder(self, every: Gtk.CheckButton, files: list[Path]) -> None:
        if self._following:
            return
        self._following = True
        for path in files:
            self._checks[path].set_active(every.get_active())
        self._following = False
        self._show_chosen()

    def _show_chosen(self) -> None:
        if self._following:
            return
        self._following = True
        for every, files in self._folders:
            count = sum(self._checks[p].get_active() for p in files)
            every.set_active(count == len(files))
            every.set_inconsistent(0 < count < len(files))
        self._following = False
        count = len(self.chosen)
        self.take.set_label(ngettext('Import %d file', 'Import %d files',
                                     count) % count)
        self.leave.set_label(_('Do not offer again'))
        for button in (self.take, self.leave):
            button.set_sensitive(count > 0)

    def _answer(self, action: Callable[[list[Path]], None]) -> None:
        chosen = self.chosen
        self.close()
        action(chosen)
