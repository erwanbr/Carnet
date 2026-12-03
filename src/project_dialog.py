# project_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Dialog to create or edit a project."""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from collections.abc import Callable
from datetime import date
from gettext import gettext as _

from gi.repository import Adw, Gio, GLib, Gtk

from .budget import DEFAULT_CURRENCY, is_currency
from .budget_page import currency_row
from .covers import CoverArt, import_cover
from .datepicker import DateRow
from .db import AUDIO, MEDIA_KINDS, PHOTO, VIDEO, Database, Project
from .media import (TemplateError, check_template, default_kind_root,
                    effective_template, suggested_media_folder,
                    template_default)
from .places import world_places
from .textutils import unique_names
from .tokenentry import TokenEntryRow
from .widgets import (FolderRow, kind_folder_title, mark_invalid,
                      template_preview)


def _split(text: str) -> list[str]:
    return [part.strip() for part in text.split(',') if part.strip()]


class ProjectDialog(Adw.Dialog):
    """Create or edit a project and hand it to `on_save`.

    Pass `project` to edit an existing one: its id and the fields that
    are not shown here are preserved.
    """

    def __init__(self, db: Database, on_save: Callable[[Project], None],
                 project: Project | None = None, **kwargs):
        editing = project is not None
        super().__init__(
            title=_('Edit Project') if editing else _('New Project'),
            content_width=480, **kwargs)
        self._db = db
        self._on_save = on_save
        self._project = project
        self._cover_path = project.cover_path if editing else ''
        self._new_cover = ''   # cover imported by this dialog, not yet saved
        self._saved = False

        self.cover = CoverArt(height=170, css_classes=['card'])
        choose = Gtk.Button(label=_('Choose Cover Image…'))
        choose.connect('clicked', lambda _btn: self._choose_cover())
        self.remove_button = Gtk.Button(label=_('Remove'))
        self.remove_button.connect('clicked',
                                   lambda _btn: self._remove_cover())
        cover_buttons = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
        cover_buttons.append(choose)
        cover_buttons.append(self.remove_button)

        self.title_row = Adw.EntryRow(title=_('Title'))
        self.start_row = DateRow(_('Field work start'))
        self.end_row = DateRow(_('Field work end'))
        self.places_row = TokenEntryRow(
            _('Places (comma separated)'),
            unique_names([*db.place_names(), *world_places()]))
        self.tags_row = TokenEntryRow(
            _('Tags (comma separated)'), db.tag_names())

        group = Adw.PreferencesGroup()
        for row in (self.title_row, self.start_row, self.end_row,
                    self.places_row, self.tags_row):
            group.add(row)

        # Media: the folders are this computer's own, the names belong to
        # the project (and are synchronised with it).
        self._root = db.media_root(project.uuid) if editing else ''
        settings = Adw.PreferencesGroup(
            title=_('Media'),
            description=_('Fields of the names: {date} {time} {name} {ext} '
                          '{camera} {reportage_day} {project} {counter}'))
        self.root_row = Adw.ActionRow(
            title=_('Media Folder on This Computer'), use_markup=False,
            activatable=True, subtitle_selectable=True)
        self.root_row.add_suffix(Gtk.Image(icon_name='folder-open-symbolic'))
        self.root_row.connect('activated', lambda _row: self._choose_root())
        settings.add(self.root_row)
        self.template_rows = {}
        self.folder_rows: dict[str, FolderRow] = {}
        self._previews = []
        own = db.own_kind_roots(project.uuid) if editing else {
            kind: default_kind_root(db, kind) for kind in MEDIA_KINDS}
        for kind, title in ((PHOTO, _('Photos Go To')),
                            (VIDEO, _('Videos Go To')),
                            (AUDIO, _('Sounds Go To'))):
            # A folder of this computer for that kind (a photo library…),
            # else the media folder above.
            row = Adw.EntryRow(title=title)
            folder = FolderRow(kind_folder_title(kind), own.get(kind, ''),
                               _('In the media folder above'),
                               lambda _path, r=row: r.emit('changed'))
            settings.add(folder)
            self.folder_rows[kind] = folder
            row.set_text(effective_template(db, project, kind) if editing
                         else template_default(db, kind))
            row.connect('changed', lambda _row: self._validate())
            settings.add(row)
            self.template_rows[kind] = row
            self._previews.append(template_preview(row, kind, lambda: (
                self.title_row.get_text(),
                self.start_row.value.isoformat() if self.start_row.value
                else None), lambda f=folder: f.path or self._root_shown()))
        budget = Adw.PreferencesGroup(title=_('Budget'))
        self.currency_row = currency_row(_('Currency'))
        self.currency_row.set_text(
            (project.currency if editing else '')
            or db.get_setting('default_currency') or DEFAULT_CURRENCY)
        self.currency_row.connect('changed', lambda _row: self._validate())
        budget.add(self.currency_row)

        if editing:
            self.title_row.set_text(project.title)
            if project.start_date:
                self.start_row.set_value(
                    date.fromisoformat(project.start_date))
            if project.end_date:
                self.end_row.set_value(date.fromisoformat(project.end_date))
            self.places_row.set_text(', '.join(project.places))
            self.tags_row.set_text(', '.join(project.tags))

        for row in (self.title_row, self.start_row, self.end_row):
            row.connect('changed', lambda _row: self._validate())
        for row in (self.title_row, self.start_row):
            row.connect('changed', lambda _row: [
                update() for update in self._previews])
        for update in self._previews:
            update()

        header = Adw.HeaderBar(show_start_title_buttons=False,
                               show_end_title_buttons=False)
        cancel = Gtk.Button(label=_('Cancel'))
        cancel.connect('clicked', lambda _btn: self.close())
        self.save_button = Gtk.Button(
            label=_('Save') if editing else _('Create'), sensitive=False,
            css_classes=['suggested-action'])
        self.save_button.connect('clicked', lambda _btn: self._save())
        header.pack_start(cancel)
        header.pack_end(self.save_button)
        self.title_row.connect('entry-activated', lambda _row: self._save())

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                          margin_top=12, margin_bottom=24,
                          margin_start=24, margin_end=24)
        content.append(self.cover)
        content.append(cover_buttons)
        content.append(group)
        content.append(settings)
        content.append(budget)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(
            Gtk.ScrolledWindow(child=content, propagate_natural_height=True))
        self.toasts = Adw.ToastOverlay(child=toolbar)
        self.set_child(self.toasts)
        self.set_focus(self.title_row)
        self.connect('closed', self._on_closed)

        self._refresh_cover()
        self._validate()

    # -- cover image ------------------------------------------------------

    def _refresh_cover(self) -> None:
        self.cover.set_cover(self._cover_path)
        self.remove_button.set_visible(bool(self._cover_path))

    def _choose_cover(self) -> None:
        images = Gtk.FileFilter(name=_('Images'))
        images.add_mime_type('image/*')
        dialog = Gtk.FileDialog(title=_('Cover Image'),
                                default_filter=images)
        dialog.open(self.get_root(), None, self._on_cover_chosen)

    def _on_cover_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            file = dialog.open_finish(result)
        except GLib.Error:
            return  # cancelled
        try:
            stored = import_cover(self._db, file.get_path())
        except (GLib.Error, OSError, TypeError) as error:
            print(f'carnet: cannot import the cover: {error}',
                  file=sys.stderr)
            self.toasts.add_toast(
                Adw.Toast(title=_('This image could not be loaded')))
            return
        self._discard_new_cover()
        self._new_cover = self._cover_path = stored
        self._refresh_cover()

    def _remove_cover(self) -> None:
        self._discard_new_cover()
        self._cover_path = ''
        self._refresh_cover()

    def _discard_new_cover(self) -> None:
        """Delete the cover imported by this dialog, if any."""
        self._db.remove_cover(self._new_cover)
        self._new_cover = ''

    def _on_closed(self, _dialog) -> None:
        if not self._saved:
            self._discard_new_cover()

    # -- validation and saving --------------------------------------------

    def _choose_root(self) -> None:
        dialog = Gtk.FileDialog(title=_('Media Folder on This Computer'))
        current = self._root_shown()
        if current and Path(current).is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(current))
        dialog.select_folder(self.get_root(), None, self._on_root_chosen)

    def _on_root_chosen(self, dialog, result) -> None:
        try:
            self._root = dialog.select_folder_finish(result).get_path()
        except GLib.Error:
            return
        self._validate()
        for update in self._previews:
            update()

    def _root_shown(self) -> str:
        """The folder chosen, or the one the Preferences suggest."""
        if self._root:
            return self._root
        draft = Project(None, self.title_row.get_text().strip())
        return suggested_media_folder(self._db, draft)

    def _save_folders(self, project: Project, root: str) -> None:
        if not project.uuid:
            return
        if root and root != self._db.media_root(project.uuid):
            self._db.set_media_root(project.uuid, root)
        own = self._db.own_kind_roots(project.uuid)
        for kind, row in self.folder_rows.items():
            if row.path != own.get(kind, ''):
                self._db.set_kind_root(project.uuid, kind, row.path)

    def _templates_ok(self) -> bool:
        ok = True
        for row in self.template_rows.values():
            try:
                check_template(row.get_text())
                mark_invalid(row, False)
            except TemplateError:
                mark_invalid(row, True)
                ok = False
        return ok

    def _validate(self) -> None:
        shown = self._root_shown()
        self.root_row.set_subtitle(shown or _('Not chosen yet'))
        self.root_row.set_tooltip_text(shown or None)
        currency_ok = is_currency(self.currency_row.get_text().strip()
                                  .upper())
        mark_invalid(self.currency_row, not currency_ok)
        settings_ok = self._templates_ok() and currency_ok
        title_ok = bool(self.title_row.get_text().strip())
        start, end = self.start_row.value, self.end_row.value
        if end and not start:
            message = _('Set a start date first')
        elif start and end and end < start:
            message = _('End is before start')
        else:
            message = ''
        self.end_row.set_subtitle(message)
        self.save_button.set_sensitive(title_ok and not message
                                       and settings_ok)

    def _save(self) -> None:
        if not self.save_button.get_sensitive():
            return
        start, end = self.start_row.value, self.end_row.value
        fields = {
            'title': self.title_row.get_text().strip(),
            'start_date': start.isoformat() if start else None,
            'end_date': end.isoformat() if end else None,
            'places': _split(self.places_row.get_text()),
            'tags': _split(self.tags_row.get_text()),
            'cover_path': self._cover_path,
        }
        for kind, row in self.template_rows.items():
            text = row.get_text().strip()
            fields[f'{kind}_template'] = (
                '' if text == template_default(self._db, kind) else text)
        currency = self.currency_row.get_text().strip().upper()
        fields['currency'] = currency
        if self._project is not None and \
                currency != self._project.currency:
            fields['exchange_rates'] = {}   # they were for the former one
        if self._project is not None:
            project = dataclasses.replace(self._project, **fields)
        else:
            project = Project(id=None, **fields)
        self._saved = True
        root = self._root_shown()
        # Where the media are, before the window reloads them (a new
        # project has its uuid once saved).
        self._save_folders(project, root)
        self._on_save(project)
        self._save_folders(project, root)
        if root:
            try:                        # ready for the first import
                Path(root).mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        self.close()
