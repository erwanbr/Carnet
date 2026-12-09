# agency_prefs.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The agencies of the preferences: where photos are sent from the field.

An agency (or a newsroom) gives an FTP, FTPS or SFTP server: the first
connection, here, asks for the password and keeps it in GNOME's keyring;
then photos are sent without asking (`agency`).
"""

from __future__ import annotations

import threading
from gettext import gettext as _
from uuid import uuid4

from gi.repository import Adw, Gio, GLib, Gtk

from . import cloud
from .agency import SIZES, Agency, load_agencies, save_agencies
from .cloud import CloudError


def N_(message: str) -> str:  # noqa: N802
    """Marks a string to translate where it is shown."""
    return message


PROTOCOLS = (
    ('ftp', N_('FTP')),
    ('ftps', N_('FTPS (FTP with TLS)')),
    ('sftp', N_('SFTP (SSH)')),
    ('', N_('Another address')),
)


def size_label(longest: int) -> str:
    if not longest:
        return _('As developed')
    if longest <= 1600:
        return _('%d pixels (satellite)') % longest
    return _('%d pixels') % longest


class AgencyDialog(Adw.Dialog):
    """Add an agency, or change one."""

    def __init__(self, parent: Gtk.Widget, on_done,
                 agency: Agency | None = None):
        super().__init__(title=_('Agency') if agency else _('Add an agency'),
                         content_width=460)
        self.parent_widget = parent
        self.on_done = on_done
        self.agency = agency
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        self.name_row = Adw.EntryRow(title=_('Name'))
        self.protocol_row = Adw.ComboRow(
            title=_('Server'), model=Gtk.StringList.new(
                [_(label) for _s, label in PROTOCOLS]))
        self.host_row = Adw.EntryRow(title=_('Address of the server'))
        self.user_row = Adw.EntryRow(title=_('User'))
        self.path_row = Adw.EntryRow(title=_('Folder on the server'))
        self.uri_row = Adw.EntryRow(title=_('Address (ftp://…)'))
        self.size_row = Adw.ComboRow(
            title=_('Size of the photos'),
            subtitle=_('Smaller ones go faster on a poor connection'),
            model=Gtk.StringList.new([size_label(s) for s in SIZES]))
        for row in (self.name_row, self.protocol_row, self.host_row,
                    self.user_row, self.path_row, self.uri_row,
                    self.size_row):
            group.add(row)
        page.add(group)
        self.status = Gtk.Label(wrap=True,
                                css_classes=['caption', 'dim-label'])
        self.button = Gtk.Button(label=_('Connect'), halign=Gtk.Align.CENTER,
                                 css_classes=['suggested-action', 'pill'],
                                 margin_bottom=6)
        self.button.connect('clicked', lambda _b: self._connect())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.append(self.status)
        box.append(self.button)
        end = Adw.PreferencesGroup()
        end.add(box)
        page.add(end)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        if agency is not None:
            self.name_row.set_text(agency.name)
            self.protocol_row.set_selected(len(PROTOCOLS) - 1)
            self.uri_row.set_text(agency.uri)
            self.size_row.set_selected(SIZES.index(agency.longest))
        self.protocol_row.connect('notify::selected',
                                  lambda *_a: self._check())
        for row in (self.name_row, self.host_row, self.uri_row):
            row.connect('changed', lambda *_a: self._check())
        self._check()

    def _uri(self) -> str:
        scheme = PROTOCOLS[self.protocol_row.get_selected()][0]
        if not scheme:
            return self.uri_row.get_text().strip()
        host = self.host_row.get_text().strip()
        if not host:
            return ''
        return cloud.make_uri(scheme, host, 0,
                              self.user_row.get_text().strip(),
                              self.path_row.get_text())

    def _check(self) -> None:
        other = not PROTOCOLS[self.protocol_row.get_selected()][0]
        for row in (self.host_row, self.user_row, self.path_row):
            row.set_visible(not other)
        self.uri_row.set_visible(other)
        self.button.set_sensitive(bool(self._uri()))

    def _connect(self) -> None:
        uri = self._uri()
        if not uri:
            return
        agency = Agency(self.agency.id if self.agency else uuid4().hex,
                        self.name_row.get_text().strip()
                        or self.host_row.get_text().strip() or uri, uri,
                        SIZES[self.size_row.get_selected()])
        self.button.set_sensitive(False)
        self.status.set_text(_('Connecting…'))
        folder = agency.folder
        operation = Gtk.MountOperation(parent=self.get_root())

        def checked(error: str) -> bool:
            if error:
                self.status.set_text(error)
                self.button.set_sensitive(True)
            else:
                self.on_done(agency)
                self.close()
            return GLib.SOURCE_REMOVE

        def check() -> None:
            error = ''
            try:
                cloud.mount(folder)
                cloud._make_dirs(folder, None)
            except CloudError as failure:
                error = str(failure)
            GLib.idle_add(checked, error)

        def mounted(source, result) -> None:
            try:
                source.mount_enclosing_volume_finish(result)
            except GLib.Error as error:
                if not error.matches(Gio.io_error_quark(),
                                     Gio.IOErrorEnum.ALREADY_MOUNTED):
                    checked(error.message)
                    return
            threading.Thread(target=check, daemon=True).start()

        if folder.get_uri_scheme() == 'file':
            threading.Thread(target=check, daemon=True).start()
        else:
            folder.mount_enclosing_volume(Gio.MountMountFlags.NONE,
                                          operation, None, mounted)


class AgenciesGroup(Adw.PreferencesGroup):
    """The list of agencies, with + to add one."""

    def __init__(self, dialog):
        super().__init__(
            title=_('Agencies'),
            description=_('FTP servers where the chosen photos are sent '
                          'from the field (Dashboard › Actions).'))
        self.dialog = dialog
        self.db = dialog.db
        self._rows: list[Gtk.Widget] = []
        add = Gtk.Button(icon_name='list-add-symbolic',
                         tooltip_text=_('Add an agency'),
                         css_classes=['flat'], valign=Gtk.Align.CENTER)
        add.connect('clicked', lambda _b: AgencyDialog(
            self, self._saved).present(self.dialog))
        self.set_header_suffix(add)
        self.show()

    def show(self) -> None:
        for row in self._rows:
            self.remove(row)
        self._rows = []
        agencies = load_agencies(self.db)
        if not agencies:
            row = Adw.ActionRow(title=_('No agency yet'),
                                subtitle=_('Add the FTP server your agency '
                                           'or newsroom gave you with +'))
            self.add(row)
            self._rows.append(row)
        for agency in agencies:
            row = Adw.ActionRow(title=agency.name, use_markup=False,
                                subtitle=f'{agency.uri} · '
                                f'{size_label(agency.longest)}',
                                activatable=True)
            row.add_prefix(Gtk.Image(icon_name='document-send-symbolic'))
            row.connect('activated', lambda _r, a=agency: AgencyDialog(
                self, self._saved, a).present(self.dialog))
            remove = Gtk.Button(icon_name='user-trash-symbolic',
                                tooltip_text=_('Remove'),
                                valign=Gtk.Align.CENTER,
                                css_classes=['flat'])
            remove.connect('clicked', lambda _b, a=agency: self._remove(a))
            row.add_suffix(remove)
            self.add(row)
            self._rows.append(row)

    def _saved(self, agency: Agency) -> None:
        agencies = [a for a in load_agencies(self.db) if a.id != agency.id]
        save_agencies(self.db, [*agencies, agency])
        self.show()

    def _remove(self, agency: Agency) -> None:
        save_agencies(self.db, [a for a in load_agencies(self.db)
                                if a.id != agency.id])
        self.show()
