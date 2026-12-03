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
from collections.abc import Callable
from datetime import date
from gettext import gettext as _

from gi.repository import Adw, Gtk, Pango

from . import documents
from .datepicker import DateRow
from .db import Document, PersonalDocument
from .widgets import RecordDialog, clear_box


class DocumentDialog(RecordDialog):
    """Add or change a document (of the reportage, or one's own)."""

    def __init__(self, document, kinds: tuple[str, ...],
                 on_save: Callable[[object], None],
                 on_delete: Callable[[], None] | None = None):
        editing = document.id is not None
        super().__init__(_('Document'), editing, on_save, on_delete)
        self._document = document
        self._kinds = kinds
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
        if document.kind in kinds:
            self.kind.set_selected(kinds.index(document.kind))
        self.title_row.set_text(document.title)
        self.number.set_text(document.number)
        if document.expires:
            self.expires.set_value(date.fromisoformat(document.expires))
        self.notes.set_text(document.notes)
        self.refresh()

    def validate(self) -> bool:
        return True

    def collect(self):
        value = self.expires.value
        return dataclasses.replace(
            self._document, kind=self._kinds[self.kind.get_selected()],
            title=self.title_row.get_text().strip(),
            number=self.number.get_text().strip(),
            expires=value.isoformat() if value else '',
            notes=self.notes.get_text().strip())


def _expiry(document) -> str:
    if not document.expires:
        return _('Does not expire')
    return _('Expires on %s') % date.fromisoformat(
        document.expires).strftime('%x')


def warning_box(warning: documents.Warning) -> Gtk.Box:
    """A red (or orange) line saying what fails."""
    box = Gtk.Box(spacing=10, css_classes=[
        'anonymity-banner' if warning.serious else 'document-notice'])
    box.append(Gtk.Image(icon_name='dialog-warning-symbolic',
                         valign=Gtk.Align.START))
    box.append(Gtk.Label(label=warning.text, xalign=0, wrap=True,
                         hexpand=True, wrap_mode=Pango.WrapMode.WORD_CHAR))
    return box


class DocumentsCard(Gtk.Box):
    """The dashboard's documents: the reportage's and one's own."""

    def __init__(self, window, alerts: Gtk.Box):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,
                         css_classes=['card'], overflow=Gtk.Overflow.HIDDEN)
        self.window = window
        # What fails is said at the top of the dashboard, not down here.
        self.alerts = alerts
        top = Gtk.Box(spacing=6, margin_start=14, margin_end=8,
                      margin_top=10, margin_bottom=4)
        top.append(Gtk.Label(label=_('Documents'), xalign=0, hexpand=True,
                             css_classes=['heading']))
        add = Gtk.Button(icon_name='list-add-symbolic',
                         tooltip_text=_('Add a document of this reportage '
                                        '(visa, accreditation…)'),
                         css_classes=['flat'])
        add.connect('clicked', lambda _b: self._edit(
            Document(None, self.project.id, 'visa')))
        top.append(add)
        self.append(top)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['navigation-sidebar'],
                                margin_bottom=6)
        self.append(self.list)
        self.refresh()

    @property
    def db(self):
        return self.window.db

    @property
    def project(self):
        return self.window.project

    def warnings(self) -> list[documents.Warning]:
        project = self.project
        return documents.warnings(
            [*self.db.documents(project.id), *self.db.personal_documents()],
            project.start_date, project.end_date)

    def refresh(self) -> None:
        clear_box(self.alerts)
        warned = self.warnings()
        for warning in warned:
            self.alerts.append(warning_box(warning))
        self.alerts.set_visible(bool(warned))
        failing = {id(w.document) for w in warned}
        clear_box(self.list)
        own = self.db.documents(self.project.id)
        mine = self.db.personal_documents()
        for document in [*own, *mine]:
            personal = isinstance(document, PersonalDocument)
            subtitle = _expiry(document)
            if personal:
                subtitle = _('Mine') + ' · ' + subtitle
            row = Adw.ActionRow(title=documents.title_of(document),
                                subtitle=subtitle, use_markup=False,
                                activatable=True)
            row.add_prefix(Gtk.Image(icon_name=documents.KINDS.get(
                document.kind, documents.KINDS['other'])[1]))
            if id(document) in failing:
                row.add_suffix(Gtk.Image(icon_name='dialog-warning-symbolic',
                                         css_classes=['error']))
            row.connect('activated', lambda _r, d=document: self._edit(d))
            self.list.append(row)
        if not own and not mine:
            self.list.append(Adw.ActionRow(
                title=_('No document yet'),
                subtitle=_('Visa, accreditation… and your passport '
                           '(Preferences › Safety)')))

    def _edit(self, document) -> None:
        personal = isinstance(document, PersonalDocument)
        kinds = documents.PERSONAL_KINDS if personal \
            else documents.PROJECT_KINDS
        save = self._save_personal if personal else self._save
        delete = None
        if document.id is not None:
            delete = (lambda: self._delete_personal(document)) if personal \
                else (lambda: self._delete(document))
        DocumentDialog(document, kinds, save, delete).present(self.window)

    def _save(self, document: Document) -> None:
        self.db.save_document(document)
        self.refresh()

    def _delete(self, document: Document) -> None:
        self.db.delete_document(document.id)
        self.refresh()

    def _save_personal(self, document: PersonalDocument) -> None:
        self.db.save_personal_document(document)
        self.refresh()

    def _delete_personal(self, document: PersonalDocument) -> None:
        self.db.delete_personal_document(document.id)
        self.refresh()


class PersonalDocumentsGroup(Adw.PreferencesGroup):
    """Preferences › Safety: the reporter's own documents."""

    def __init__(self, dialog):
        super().__init__(
            title=_('My documents'),
            description=_('Checked for every reportage: Carnet says what '
                          'would expire before the end of the field work, '
                          'and a passport valid less than six months after '
                          'the return.'))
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
                       lambda d: self._done(
                           self.db.save_personal_document(d)),
                       delete).present(self.dialog)

    def _done(self, _result=None) -> None:
        self.show()
