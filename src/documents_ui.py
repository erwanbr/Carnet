# documents_ui.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Travel documents in the interface: the Documents card of the
dashboard (the reportage's and the reporter's own, with what would fail
them), the reporter's own in Preferences › Safety, and the dialog to add
or change one (see `documents`)."""

from __future__ import annotations

import dataclasses
import sys
from collections.abc import Callable
from datetime import date
from gettext import gettext as _

from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from . import documents, roles
from .datepicker import DateRow
from .db import Document, PersonalDocument, StoredFile
from .files_store import add_file
from .widgets import RecordDialog, clear_box


def scan_path(db, document) -> Path | None:
    """Where the scan of a document is on this computer."""
    if isinstance(document, PersonalDocument):
        return db.personal_scan(document)
    if not document.scan:
        return None
    stored = db.record_by_uuid(StoredFile, 'files', document.scan)
    path = db.stored_path(stored) if stored is not None else None
    return path if path is not None and path.is_file() else None


def open_file(parent: Gtk.Widget, path: Path) -> None:
    Gtk.FileLauncher.new(Gio.File.new_for_path(str(path))).launch(
        parent.get_root(), None, None)


def scan_button(parent: Gtk.Widget, path: Path) -> Gtk.Button:
    button = Gtk.Button(icon_name='image-x-generic-symbolic',
                        valign=Gtk.Align.CENTER, css_classes=['flat'],
                        tooltip_text=_('Open the scan'))
    button.connect('clicked', lambda _b: open_file(parent, path))
    return button


def save_personal(db, answer: tuple) -> None:
    """Save one's own document, and its scan kept apart."""
    document, scan = answer
    try:
        if isinstance(scan, Path):
            db.set_personal_scan(document, scan)
        elif scan == '':
            db.set_personal_scan(document, None)
    except OSError as error:
        print(f'carnet: cannot keep the scan: {error}', file=sys.stderr)
    db.save_personal_document(document)


class DocumentDialog(RecordDialog):
    """Add or change a document (of the reportage, or one's own)."""

    def __init__(self, document, kinds: tuple[str, ...],
                 on_save: Callable[[object], None],
                 on_delete: Callable[[], None] | None = None,
                 scan: Path | None = None):
        editing = document.id is not None
        super().__init__(_('Document'), editing, on_save, on_delete)
        self._document = document
        self._kinds = kinds
        self._scan = scan           # the one kept now
        self._new_scan: Path | str | None = None    # '' to remove it
        self.kind = Adw.ComboRow(title=_('Kind'), model=Gtk.StringList.new(
            [documents.kind_name(k) for k in kinds]))
        self.title_row = Adw.EntryRow(title=_('Name (optional)'))
        self.number = Adw.EntryRow(title=_('Number'))
        self.expires = DateRow(_('Expires on'))
        self.notes = Adw.EntryRow(title=_('Notes'))
        group = Adw.PreferencesGroup()
        for row in (self.kind, self.title_row, self.number, self.expires,
                    self.notes):
            group.add(row)
        self.content.append(group)
        # A scan of it, always at hand (in the project's Files, or kept
        # apart for one's own documents).
        self.scan_row = Adw.ActionRow(title=_('Scan'), use_markup=False)
        self.open_scan = Gtk.Button(
            icon_name='image-x-generic-symbolic', valign=Gtk.Align.CENTER,
            css_classes=['flat'], tooltip_text=_('Open the scan'))
        self.open_scan.connect('clicked', lambda _b: open_file(
            self, self._shown_scan()))
        self.clear_scan = Gtk.Button(
            icon_name='edit-clear-symbolic', valign=Gtk.Align.CENTER,
            css_classes=['flat'], tooltip_text=_('No scan'))
        self.clear_scan.connect('clicked', lambda _b: self._set_scan(''))
        choose = Gtk.Button(icon_name='document-open-symbolic',
                            valign=Gtk.Align.CENTER, css_classes=['flat'],
                            tooltip_text=_('Choose the scan (image or PDF)'))
        choose.connect('clicked', lambda _b: self._choose_scan())
        for button in (self.open_scan, self.clear_scan, choose):
            self.scan_row.add_suffix(button)
        scans = Adw.PreferencesGroup()
        scans.add(self.scan_row)
        self.content.append(scans)
        self._show_scan()
        if document.kind in kinds:
            self.kind.set_selected(kinds.index(document.kind))
        self.title_row.set_text(document.title)
        self.number.set_text(document.number)
        if document.expires:
            self.expires.set_value(date.fromisoformat(document.expires))
        self.notes.set_text(document.notes)
        self.refresh()

    def _shown_scan(self) -> Path | None:
        if self._new_scan == '':
            return None
        return self._new_scan if isinstance(self._new_scan, Path) \
            else self._scan

    def _show_scan(self) -> None:
        shown = self._shown_scan()
        self.scan_row.set_subtitle(shown.name if shown is not None
                                   else _('None'))
        self.open_scan.set_visible(shown is not None)
        self.clear_scan.set_visible(shown is not None)

    def _set_scan(self, scan: Path | str) -> None:
        self._new_scan = scan
        self._show_scan()

    def _choose_scan(self) -> None:
        kinds = Gtk.FileFilter(name=_('Images and PDF'))
        kinds.add_mime_type('image/*')
        kinds.add_mime_type('application/pdf')
        dialog = Gtk.FileDialog(title=_('Scan'), default_filter=kinds)

        def chosen(source, result) -> None:
            try:
                self._set_scan(Path(source.open_finish(result).get_path()))
            except GLib.Error:
                return
        dialog.open(self.get_root(), None, chosen)

    def validate(self) -> bool:
        return True

    def collect(self):
        """(the document, the scan's change: None, a file, '' none)."""
        value = self.expires.value
        return dataclasses.replace(
            self._document, kind=self._kinds[self.kind.get_selected()],
            title=self.title_row.get_text().strip(),
            number=self.number.get_text().strip(),
            expires=value.isoformat() if value else '',
            notes=self.notes.get_text().strip()), self._new_scan


def _expiry(document) -> str:
    if not document.expires:
        return _('Does not expire')
    return _('Expires on %s') % date.fromisoformat(
        document.expires).strftime('%x')


def project_warnings(window) -> list[documents.Warning]:
    """What would fail the reportage: its documents, and one's own."""
    db, project = window.db, window.project
    return documents.warnings(
        [*db.documents(project.id), *db.personal_documents()],
        project.start_date, project.end_date)


class DocumentsDialog(Adw.Dialog):
    """The documents of the reportage and one's own; `changed` is called
    when one is added, changed or removed."""

    def __init__(self, window, changed: Callable[[], None]):
        super().__init__(title=_('Documents'), content_width=520,
                         content_height=460)
        self.window = window
        self.changed = changed
        add = Gtk.Button(icon_name='list-add-symbolic',
                         tooltip_text=_('Add a document of this reportage '
                                        '(visa, accreditation…)'))
        add.connect('clicked', lambda _b: self._edit(
            Document(None, self.project.id, 'visa')))
        header = Adw.HeaderBar()
        header.pack_start(add)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['boxed-list'],
                                valign=Gtk.Align.START, margin_top=12,
                                margin_bottom=24, margin_start=18,
                                margin_end=18)
        view = Adw.ToolbarView(content=Gtk.ScrolledWindow(
            child=self.list, hscrollbar_policy=Gtk.PolicyType.NEVER))
        view.add_top_bar(header)
        self.set_child(view)
        self.refresh()

    @property
    def db(self):
        return self.window.db

    @property
    def project(self):
        return self.window.project

    def refresh(self) -> None:
        warned = {(type(w.document), w.document.id): w.text
                  for w in project_warnings(self.window)}
        clear_box(self.list)
        own = self.db.documents(self.project.id)
        mine = self.db.personal_documents()
        for document in [*own, *mine]:
            personal = isinstance(document, PersonalDocument)
            subtitle = _expiry(document)
            if personal:
                subtitle = _('Mine') + ' · ' + subtitle
            why = warned.get((type(document), document.id))
            if why:
                subtitle += '\n' + why
            row = Adw.ActionRow(title=documents.title_of(document),
                                subtitle=subtitle, use_markup=False,
                                activatable=True)
            row.add_prefix(Gtk.Image(icon_name=documents.KINDS.get(
                document.kind, documents.KINDS['other'])[1]))
            if why:
                row.add_css_class('action-warning')
            scan = scan_path(self.db, document)
            if scan is not None:
                row.add_suffix(scan_button(self, scan))
            row.connect('activated', lambda _r, d=document: self._edit(d))
            self.list.append(row)
        if not own and not mine:
            self.list.append(Adw.ActionRow(
                title=_('No document yet'),
                subtitle=_('Visa, accreditation… and your passport '
                           '(Preferences › Safety)')))

    def _refresh(self) -> None:
        self.refresh()
        self.changed()

    def _edit(self, document) -> None:
        personal = isinstance(document, PersonalDocument)
        kinds = documents.PERSONAL_KINDS if personal \
            else documents.PROJECT_KINDS
        save = self._save_personal if personal else self._save
        delete = None
        if document.id is not None:
            delete = (lambda: self._delete_personal(document)) if personal \
                else (lambda: self._delete(document))
        DocumentDialog(document, kinds, save, delete,
                       scan_path(self.db, document)).present(self.window)

    def _save(self, answer: tuple) -> None:
        document, scan = answer
        if isinstance(scan, Path):
            # Kept in the project's Files, folder Documents.
            try:
                stored = add_file(
                    self.db, self.project, scan, roles.DOCUMENTS,
                    name=f'{documents.title_of(document)} – {scan.name}')
            except OSError as error:
                self.window.toast(_('The scan could not be kept: %s')
                                  % error.strerror)
            else:
                document.scan = stored.uuid
                self.window.files.refresh()
        elif scan == '':
            document.scan = ''          # the file stays in Files
        self.db.save_document(document)
        self._refresh()

    def _delete(self, document: Document) -> None:
        self.db.delete_document(document.id)
        self._refresh()

    def _save_personal(self, answer: tuple) -> None:
        save_personal(self.db, answer)
        self._refresh()

    def _delete_personal(self, document: PersonalDocument) -> None:
        self.db.delete_personal_document(document.id)
        self._refresh()


class PersonalDocumentsGroup(Adw.PreferencesGroup):
    """Preferences › Safety: the reporter's own documents."""

    def __init__(self, dialog):
        super().__init__(title=_('My documents'))
        self.dialog = dialog
        self.db = dialog.db
        self._rows: list[Gtk.Widget] = []
        add = Gtk.Button(icon_name='list-add-symbolic',
                         tooltip_text=_('Add a document'),
                         css_classes=['flat'], valign=Gtk.Align.CENTER)
        add.connect('clicked', lambda _b: self._edit(
            PersonalDocument(None, 'passport')))
        self.set_header_suffix(add)
        self.show()

    def show(self) -> None:
        for row in self._rows:
            self.remove(row)
        self._rows = []
        mine = self.db.personal_documents()
        if not mine:
            row = Adw.ActionRow(title=_('No document yet'),
                                subtitle=_('Passport, press card, '
                                           'insurance…: add them with +'))
            self.add(row)
            self._rows.append(row)
        for document in mine:
            row = Adw.ActionRow(title=documents.title_of(document),
                                subtitle=_expiry(document),
                                use_markup=False, activatable=True)
            row.add_prefix(Gtk.Image(icon_name=documents.KINDS.get(
                document.kind, documents.KINDS['other'])[1]))
            scan = self.db.personal_scan(document)
            if scan is not None:
                row.add_suffix(scan_button(self, scan))
            row.add_suffix(Gtk.Image(icon_name='go-next-symbolic',
                                     css_classes=['dim-label']))
            row.connect('activated', lambda _r, d=document: self._edit(d))
            self.add(row)
            self._rows.append(row)

    def _edit(self, document: PersonalDocument) -> None:
        delete = None
        if document.id is not None:
            delete = lambda: self._done(  # noqa: E731
                self.db.delete_personal_document(document.id))
        DocumentDialog(document, documents.PERSONAL_KINDS,
                       lambda answer: self._done(
                           save_personal(self.db, answer)),
                       delete, self.db.personal_scan(document)).present(
                           self.dialog)

    def _done(self, _result=None) -> None:
        self.show()
