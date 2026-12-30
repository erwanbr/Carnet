# files_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The files of the project, in a dialog opened from the Dashboard:
documents of any kind, in folders, with tags.

Added files are copied into Carnet's data folder, so they travel with the
backups. Copies run in a thread; the database is only used from the main
thread.
"""

from __future__ import annotations

import shutil
import sys
import threading
from collections.abc import Callable
from datetime import date, datetime
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from .dates import format_date
from .db import Folder, StoredFile
from .textutils import fold
from .tokenentry import TokenEntryRow
from .widgets import (RecordDialog, ask_name, clear_box, confirm, plain_row,
                      wrap_box)


def _split(text: str) -> list[str]:
    return [part.strip() for part in text.split(',') if part.strip()]


def copy_in_thread(source: Path, target: Path,
                   done: Callable[[OSError | None], None]) -> None:
    """Copy a file without blocking the interface; `done` runs after it,
    in the main thread, with the error if there was one."""
    def work() -> None:
        error = None
        try:
            shutil.copyfile(source, target)
        except OSError as failure:
            error = failure
        GLib.idle_add(finish, error)

    def finish(error: OSError | None) -> bool:
        done(error)
        return GLib.SOURCE_REMOVE

    threading.Thread(target=work, daemon=True).start()


class FilesPage(Gtk.Box):
    """Folders and files of the project, one folder at a time.

    The search field looks through every folder.
    """

    def __init__(self, window, **kwargs):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.window = window
        self._folder_id: int | None = None
        self._folders: dict[int, Folder] = {}
        self._files: list[StoredFile] = []
        self._copying = 0

        self.path_box = Gtk.Box(spacing=2, hexpand=True,
                                overflow=Gtk.Overflow.HIDDEN)
        self.search = Gtk.SearchEntry(
            placeholder_text=_('Search files and tags'), width_chars=14)
        self.search.connect('search-changed', lambda _entry: self._fill())
        new_folder = Gtk.Button(icon_name='folder-new-symbolic',
                                tooltip_text=_('New folder'))
        new_folder.connect('clicked', lambda _btn: self._new_folder())
        add = Gtk.Button(child=Adw.ButtonContent(
            icon_name='list-add-symbolic', label=_('Add files…')),
            css_classes=['suggested-action'])
        add.connect('clicked', lambda _btn: self._choose_files())
        toolbar = Gtk.Box(spacing=6)
        for widget in (self.path_box, self.search, new_folder, add):
            toolbar.append(widget)

        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['boxed-list'],
                                valign=Gtk.Align.START)
        self.empty = Adw.StatusPage(
            icon_name='folder-symbolic', vexpand=True,
            title=_('No files yet'),
            description=_('Contracts, accreditations, tickets, maps…'
                          ' Drop files here or add them.'))
        self.progress = Gtk.Label(css_classes=['dim-label'], visible=False)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                          margin_top=24, margin_bottom=24,
                          margin_start=24, margin_end=24)
        for widget in (toolbar, self.progress, self.list, self.empty):
            content.append(widget)
        self.append(Gtk.ScrolledWindow(
            child=Adw.Clamp(maximum_size=1000, child=content), vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER))

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect('drop', self._on_drop)
        self.add_controller(drop)
        self.refresh()

    @property
    def db(self):
        return self.window.db

    @property
    def project(self):
        return self.window.project

    # -- content ----------------------------------------------------------

    def refresh(self) -> None:
        pid = self.project.id
        self._folders = {f.id: f for f in self.db.folders(pid)}
        if self._folder_id not in self._folders:
            self._folder_id = None
        self._files = self.db.files(pid)
        dashboard = getattr(self.window, 'dashboard', None)
        if dashboard is not None:
            dashboard.exports.show_files()
        self._fill_path()
        self._fill()

    def _folder_path(self, folder_id: int | None) -> list[Folder]:
        path = []
        seen = set()
        while folder_id is not None and folder_id not in seen:
            seen.add(folder_id)
            folder = self._folders.get(folder_id)
            if folder is None:
                break
            path.insert(0, folder)
            folder_id = folder.parent_id
        return path

    def _path_text(self, folder_id: int | None) -> str:
        names = [f.name for f in self._folder_path(folder_id)]
        return ' / '.join([_('Files'), *names])

    def _fill_path(self) -> None:
        clear_box(self.path_box)
        steps = [(None, _('Files'))] + [
            (f.id, f.name) for f in self._folder_path(self._folder_id)]
        for index, (folder_id, name) in enumerate(steps):
            if index:
                self.path_box.append(Gtk.Image(
                    icon_name='go-next-symbolic', css_classes=['dim-label']))
            last = index == len(steps) - 1
            button = Gtk.Button(
                label=name, css_classes=['flat'] + (['heading'] if last
                                                    else []))
            button.connect('clicked', self._on_path_clicked, folder_id)
            self.path_box.append(button)

    def _on_path_clicked(self, _button, folder_id: int | None) -> None:
        self.open_folder(folder_id)

    def open_folder(self, folder_id: int | None) -> None:
        self._folder_id = folder_id
        self.search.set_text('')
        self._fill_path()
        self._fill()

    def _count(self, folder_id: int) -> int:
        folders = sum(1 for f in self._folders.values()
                      if f.parent_id == folder_id)
        return folders + sum(1 for f in self._files
                             if f.folder_id == folder_id)

    def _fill(self) -> None:
        clear_box(self.list)
        needle = fold(self.search.get_text().strip())
        if needle:
            folders = []
            files = [f for f in self._files if needle in fold(
                ' '.join([f.name, f.original_name, *f.tags]))]
        else:
            folders = [f for f in self._folders.values()
                       if f.parent_id == self._folder_id]
            files = [f for f in self._files
                     if f.folder_id == self._folder_id]
        for folder in sorted(folders, key=lambda f: fold(f.name)):
            self.list.append(self._folder_row(folder))
        for stored in files:
            self.list.append(self._file_row(stored, show_folder=bool(
                needle)))
        self.list.set_visible(bool(folders or files))
        self.empty.set_visible(not (folders or files))
        if needle:
            self.empty.set_title(_('No results'))
            self.empty.set_description(
                _('No file name or tag matches the search.'))
        elif self._folder_id is None:
            self.empty.set_title(_('No files yet'))
            self.empty.set_description(
                _('Contracts, accreditations, tickets, maps… Drop files '
                  'here or add them.'))
        else:
            self.empty.set_title(_('Empty folder'))
            self.empty.set_description(_('Drop files here or add them.'))

    def _menu_button(self, items: list[tuple[str, Callable[[], None]]],
                     ) -> Gtk.MenuButton:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        popover = Gtk.Popover(child=box, css_classes=['menu'])
        for label, callback in items:
            button = Gtk.Button(label=label, css_classes=['flat'])
            button.get_child().set_xalign(0)
            button.connect('clicked', self._on_menu_item, popover, callback)
            box.append(button)
        return Gtk.MenuButton(icon_name='view-more-symbolic',
                              valign=Gtk.Align.CENTER, popover=popover,
                              tooltip_text=_('More'),
                              css_classes=['flat'])

    @staticmethod
    def _on_menu_item(_button, popover: Gtk.Popover,
                      callback: Callable[[], None]) -> None:
        popover.popdown()
        callback()

    def _folder_row(self, folder: Folder) -> Adw.ActionRow:
        count = self._count(folder.id)
        row = plain_row(folder.name,
                        ngettext('%d item', '%d items', count) % count,
                        activatable=True)
        row.add_prefix(Gtk.Image(icon_name='folder-symbolic',
                                 pixel_size=32, css_classes=['accent']))
        row.add_suffix(self._menu_button([
            (_('Rename…'), lambda: self._rename_folder(folder)),
            (_('Delete'), lambda: self._delete_folder(folder)),
        ]))
        row.add_suffix(Gtk.Image(icon_name='go-next-symbolic',
                                 css_classes=['dim-label']))
        row.connect('activated', lambda _row: self.open_folder(folder.id))
        return row

    def _file_row(self, stored: StoredFile,
                  show_folder: bool) -> Adw.ActionRow:
        mime = stored.mime or 'application/octet-stream'
        details = [Gio.content_type_get_description(mime),
                   GLib.format_size(stored.size)]
        added = _added_day(stored.added_at)
        if added is not None:
            details.append(format_date(added))
        if show_folder:
            details.insert(0, self._path_text(stored.folder_id))
        row = plain_row(stored.name, ' · '.join(details), activatable=True,
                        subtitle_lines=1, tooltip_text=_('Open'))
        row.add_prefix(Gtk.Image(
            gicon=Gio.content_type_get_symbolic_icon(mime), pixel_size=32,
            css_classes=['dim-label']))
        if stored.tags:
            tags = wrap_box(4, 2, halign=Gtk.Align.END,
                            valign=Gtk.Align.CENTER)
            for tag in stored.tags:
                tags.append(Gtk.Label(label=f'#{tag}',
                                      ellipsize=Pango.EllipsizeMode.END,
                                      max_width_chars=16,
                                      css_classes=['caption', 'accent']))
            row.add_suffix(tags)
        row.add_suffix(self._menu_button([
            (_('Open'), lambda: self._open(stored)),
            (_('Show in folder'), lambda: self._show_in_folder(stored)),
            (_('Rename, tags and folder…'), lambda: self._edit(stored)),
            (_('Save a copy…'), lambda: self._save_copy(stored)),
            (_('Delete'), lambda: self._delete_file(stored)),
        ]))
        row.connect('activated', lambda _row: self._open(stored))
        return row

    # -- folders ----------------------------------------------------------

    def _new_folder(self) -> None:
        ask_name(self.window, _('New folder'), _('Create'),
                 self._create_folder)

    def _create_folder(self, name: str) -> None:
        self.db.save_folder(Folder(None, self.project.id, self._folder_id,
                                   name))
        self.refresh()

    def _rename_folder(self, folder: Folder) -> None:
        def rename(name: str) -> None:
            folder.name = name
            self.db.save_folder(folder)
            self.refresh()
        ask_name(self.window, _('Rename folder'), _('Rename'), rename,
                 folder.name)

    def _delete_folder(self, folder: Folder) -> None:
        inside = set(self.db.folder_descendants(folder.id))
        files = sum(1 for f in self._files if f.folder_id in inside)
        body = (ngettext('The folder and the %d file it holds will be '
                         'deleted for good.',
                         'The folder and the %d files it holds will be '
                         'deleted for good.', files) % files
                if files else _('The empty folder will be deleted.'))

        def delete() -> None:
            self.db.delete_folder(folder.id)
            self.refresh()
            self.window.toast(_('Folder deleted'))
        confirm(self.window, _('Delete “%s”?') % folder.name, body,
                _('Delete'), delete)

    # -- adding files -----------------------------------------------------

    def _choose_files(self) -> None:
        dialog = Gtk.FileDialog(title=_('Add files'))
        dialog.open_multiple(self.window, None, self._on_files_chosen)

    def _on_files_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error:
            return  # cancelled
        self.add_files([files.get_item(i) for i in range(files.get_n_items())])

    def _on_drop(self, _target, value, _x, _y) -> bool:
        self.add_files(value.get_files())
        return True

    def add_files(self, files: list[Gio.File]) -> None:
        """Copy files into the current folder (folders are skipped)."""
        skipped = 0
        for file in files:
            path = Path(file.get_path() or '')
            if not path.is_file():
                skipped += 1
                continue
            self._add_file(path)
        if skipped:
            self.window.toast(_('Only files can be added, not folders'))

    def _add_file(self, source: Path) -> None:
        mime, _uncertain = Gio.content_type_guess(source.name, None)
        try:
            record = StoredFile(
                None, self.project.id, self._folder_id, source.name,
                self.db.new_stored_name(self.project.uuid, source.name),
                original_name=source.name, mime=mime or '',
                size=source.stat().st_size)
        except OSError as error:
            print(f'carnet: cannot add {source}: {error}', file=sys.stderr)
            self.window.toast(_('“%s” could not be copied') % source.name)
            return
        self._copying += 1
        self._show_progress()
        copy_in_thread(source, self.db.stored_path(record.stored_name),
                       lambda error: self._on_copied(record, error))

    def _show_progress(self) -> None:
        self.progress.set_visible(self._copying > 0)
        self.progress.set_label(ngettext(
            'Copying %d file…', 'Copying %d files…', self._copying)
            % self._copying)

    def _on_copied(self, record: StoredFile, error: OSError | None) -> None:
        self._copying -= 1
        self._show_progress()
        if error is not None:
            print(f'carnet: cannot copy {record.original_name}: {error}',
                  file=sys.stderr)
            self.db.remove_stored([record.stored_name])
            self.window.toast(_('“%s” could not be copied')
                              % record.original_name)
            return
        self.db.save_file(record)
        self.refresh()

    # -- one file ---------------------------------------------------------

    def _open(self, stored: StoredFile) -> None:
        path = self.db.stored_path(stored)
        if path is None or not path.is_file():
            self.window.toast(_('This file is missing'))
            return
        launcher = Gtk.FileLauncher.new(Gio.File.new_for_path(str(path)))
        launcher.launch(self.window, None, self._on_launched)

    def _show_in_folder(self, stored: StoredFile) -> None:
        """The file itself, selected in the file manager."""
        path = self.db.stored_path(stored)
        if path is None or not path.is_file():
            self.window.toast(_('This file is missing'))
            return
        Gtk.FileLauncher.new(Gio.File.new_for_path(
            str(path))).open_containing_folder(self.window, None, None)

    def _on_launched(self, launcher: Gtk.FileLauncher, result) -> None:
        try:
            launcher.launch_finish(result)
        except GLib.Error as error:
            if not error.matches(Gtk.dialog_error_quark(),
                                 Gtk.DialogError.DISMISSED):
                self.window.toast(_('No application can open this file'))

    def _edit(self, stored: StoredFile) -> None:
        FileDialog(stored, self._folders, self._path_text,
                   self.db.file_tag_names(self.project.id),
                   self._save_file).present(self.window)

    def _save_file(self, stored: StoredFile) -> None:
        self.db.save_file(stored)
        self.refresh()

    def _save_copy(self, stored: StoredFile) -> None:
        dialog = Gtk.FileDialog(title=_('Save a copy'),
                                initial_name=stored.name)
        dialog.save(self.window, None,
                    lambda d, result: self._on_copy_target(d, result, stored))

    def _on_copy_target(self, dialog: Gtk.FileDialog, result,
                        stored: StoredFile) -> None:
        try:
            target = dialog.save_finish(result)
        except GLib.Error:
            return  # cancelled
        source = self.db.stored_path(stored)
        if source is None or target.get_path() is None:
            self.window.toast(_('This file is missing'))
            return

        def done(error: OSError | None) -> None:
            self.window.toast(_('Copy saved') if error is None
                              else _('The copy could not be saved'))
        copy_in_thread(source, Path(target.get_path()), done)

    def _delete_file(self, stored: StoredFile) -> None:
        def delete() -> None:
            self.db.delete_file(stored.id)
            self.refresh()
            self.window.toast(_('File deleted'))
        confirm(self.window, _('Delete “%s”?') % stored.name,
                _('Carnet’s copy of the file will be deleted for good.'),
                _('Delete'), delete)


def _added_day(added_at: str) -> date | None:
    try:
        return datetime.fromisoformat(
            added_at.replace('Z', '+00:00')).astimezone().date()
    except ValueError:
        return None


class FileDialog(RecordDialog):
    """Rename a file, give it tags, move it to another folder."""

    def __init__(self, stored: StoredFile, folders: dict[int, Folder],
                 path_text: Callable[[int | None], str],
                 tag_names: list[str],
                 on_save: Callable[[StoredFile], None]):
        super().__init__(_('File'), True, on_save)
        self._stored = stored

        self.name_row = Adw.EntryRow(title=_('Name'), text=stored.name)
        self.tags_row = TokenEntryRow(_('Tags (comma separated)'),
                                      tag_names)
        self.tags_row.set_text(', '.join(stored.tags))
        self._folder_ids: list[int | None] = [None] + sorted(
            folders, key=lambda fid: fold(path_text(fid)))
        self.folder_row = Adw.ComboRow(
            title=_('Folder'), use_markup=False, model=Gtk.StringList.new(
                [path_text(fid) for fid in self._folder_ids]))
        self.folder_row.set_selected(
            self._folder_ids.index(stored.folder_id)
            if stored.folder_id in self._folder_ids else 0)
        group = Adw.PreferencesGroup()
        for row in (self.name_row, self.tags_row, self.folder_row):
            group.add(row)

        info = Adw.PreferencesGroup()
        mime = stored.mime or 'application/octet-stream'
        for title, value in (
                (_('Original name'), stored.original_name),
                (_('Type'), Gio.content_type_get_description(mime)),
                (_('Size'), GLib.format_size(stored.size))):
            if value:
                info.add(plain_row(title, value, css_classes=['property']))
        self.content.append(group)
        self.content.append(info)

        self.name_row.connect('changed', self.refresh)
        self.name_row.connect('entry-activated', lambda _row: self.save())
        self.set_focus(self.name_row)
        self.refresh()

    def validate(self) -> bool:
        return bool(self.name_row.get_text().strip())

    def collect(self) -> StoredFile:
        stored = self._stored
        stored.name = self.name_row.get_text().strip()
        stored.tags = _split(self.tags_row.get_text())
        stored.folder_id = self._folder_ids[self.folder_row.get_selected()]
        return stored
