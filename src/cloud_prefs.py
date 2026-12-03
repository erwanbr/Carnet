# cloud_prefs.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Preferences › Cloud: the servers projects are sent to.

Adding a server connects to it once, interactively (GNOME asks for the
password, offers to remember it, shows an unknown server's identity):
afterwards Carnet connects alone. The passphrase of an encrypted server
is kept in GNOME's keyring; given on a second computer, it is checked
against what the first one sent.
"""

from __future__ import annotations

import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path
from uuid import uuid4

from gi.repository import Adw, Gio, GLib, Gtk

from . import cloud
from .cloud import MINIMUM_PASSPHRASE, PROTOCOLS, CloudError, Destination
from .cloud_service import (LIMITS, forget_passphrase, lookup_passphrase,
                            store_passphrase)
from .widgets import confirm


def limit_label(limit: int) -> str:
    if not limit:
        return _('No Limit')
    return _('%s per second') % GLib.format_size(limit)


def connect(parent: Gtk.Widget, destination: Destination,
            passphrase: str, on_done) -> None:
    """Connect interactively, then check (or set up) the passphrase in a
    thread; `on_done(error)` in the main thread."""
    root = destination.root
    operation = Gtk.MountOperation(parent=parent.get_root())

    def checked(error: str) -> bool:
        on_done(error)
        return GLib.SOURCE_REMOVE

    def check() -> None:
        error = ''
        try:
            cloud.mount(root)
            cloud.open_keys(destination, passphrase, create=True)
            if not destination.encrypt:
                cloud._make_dirs(root, None)
        except CloudError as failure:
            error = str(failure)
        except GLib.Error as failure:
            error = failure.message
        GLib.idle_add(checked, error)

    def mounted(source, result) -> None:
        try:
            source.mount_enclosing_volume_finish(result)
        except GLib.Error as error:
            if not error.matches(Gio.io_error_quark(),
                                 Gio.IOErrorEnum.ALREADY_MOUNTED):
                on_done(error.message)
                return
        threading.Thread(target=check, daemon=True).start()

    if root.get_uri_scheme() == 'file':
        threading.Thread(target=check, daemon=True).start()
    else:
        root.mount_enclosing_volume(Gio.MountMountFlags.NONE, operation,
                                    None, mounted)


class ServerDialog(Adw.Dialog):
    """Add a server (or give the passphrase of one on this computer)."""

    def __init__(self, app, on_added, destination: Destination | None = None):
        super().__init__(title=_('Server') if destination
                         else _('Add a Server'), content_width=460)
        self.app = app
        self.on_added = on_added
        self.existing = destination
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        self.name_row = Adw.EntryRow(title=_('Name'))
        self.protocol_row = Adw.ComboRow(
            title=_('Protocol'), model=Gtk.StringList.new(
                [label for _s, label in PROTOCOLS]))
        self.host_row = Adw.EntryRow(title=_('Server'))
        self.port_row = Adw.SpinRow.new_with_range(0, 65535, 1)
        self.port_row.set_title(_('Port'))
        self.port_row.set_subtitle(_('0: the usual one'))
        self.user_row = Adw.EntryRow(title=_('User'))
        self.folder_row = Adw.EntryRow(title=_('Folder on the Server'))
        self.uri_row = Adw.EntryRow(
            title=_('Or an Address (sftp://…, davs://…, file://…)'))
        for row in (self.name_row, self.protocol_row, self.host_row,
                    self.port_row, self.user_row, self.folder_row,
                    self.uri_row):
            group.add(row)
        page.add(group)
        secret = Adw.PreferencesGroup(
            title=_('Encryption'),
            description=_('Everything is encrypted before it leaves this '
                          'computer, names included: the server learns '
                          'nothing but sizes. Without the passphrase '
                          'nobody, you included, can read the copies: '
                          'write it down somewhere safe.'))
        self.encrypt_row = Adw.SwitchRow(
            title=_('Encrypt'), active=True,
            subtitle=_('Off: a readable mirror, same folders and names, '
                       'where another computer of yours finds the media. '
                       'Only on a server of yours.'))
        self.pass_row = Adw.PasswordEntryRow(title=_('Passphrase'))
        self.again_row = Adw.PasswordEntryRow(title=_('Passphrase Again'))
        for row in (self.encrypt_row, self.pass_row, self.again_row):
            secret.add(row)
        self.encrypt_row.connect('notify::active', lambda *_a: self._check())
        page.add(secret)
        self.status = Gtk.Label(wrap=True, xalign=0,
                                css_classes=['caption'], margin_start=12,
                                margin_end=12)
        self.button = Gtk.Button(label=_('Connect'), halign=Gtk.Align.CENTER,
                                 css_classes=['suggested-action', 'pill'],
                                 margin_bottom=18)
        self.button.connect('clicked', lambda _b: self._connect())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.append(page)
        box.append(self.status)
        box.append(self.button)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        for row in (self.name_row, self.host_row, self.uri_row,
                    self.pass_row, self.again_row):
            row.connect('changed', lambda *_a: self._check())
        if destination is not None:
            self.name_row.set_text(destination.name)
            self.uri_row.set_text(destination.uri)
            self.encrypt_row.set_active(destination.encrypt)
            for row in (self.name_row, self.protocol_row, self.host_row,
                        self.port_row, self.user_row, self.folder_row,
                        self.uri_row, self.encrypt_row):
                row.set_sensitive(False)
        self._check()

    def _uri(self) -> str:
        typed = self.uri_row.get_text().strip()
        if typed:
            return typed
        host = self.host_row.get_text().strip()
        if not host:
            return ''
        scheme = PROTOCOLS[self.protocol_row.get_selected()][0]
        return cloud.make_uri(scheme, host, int(self.port_row.get_value()),
                              self.user_row.get_text().strip(),
                              self.folder_row.get_text())

    def _check(self) -> bool:
        encrypt = self.encrypt_row.get_active()
        self.pass_row.set_visible(encrypt)
        self.again_row.set_visible(encrypt and self.existing is None)
        passphrase = self.pass_row.get_text()
        problem = ''
        if not self._uri():
            problem = _('Give the server and its folder.')
        elif encrypt and len(passphrase) < MINIMUM_PASSPHRASE:
            problem = _('The passphrase needs at least %d characters.') \
                % MINIMUM_PASSPHRASE
        elif encrypt and self.existing is None and \
                passphrase != self.again_row.get_text():
            problem = _('The two passphrases differ.')
        self.status.set_text(problem)
        self.button.set_sensitive(not problem)
        return not problem

    def _connect(self) -> None:
        if not self._check():
            return
        destination = self.existing or Destination(
            uuid4().hex, self.name_row.get_text().strip()
            or self.host_row.get_text().strip() or self._uri(),
            self._uri(), self.encrypt_row.get_active())
        passphrase = self.pass_row.get_text()
        self.button.set_sensitive(False)
        self.status.set_text(_('Connecting…'))

        def done(error: str) -> None:
            if error:
                self.status.set_text(error)
                self.button.set_sensitive(True)
                return
            if destination.encrypt:
                store_passphrase(destination, passphrase)
            self.on_added(destination)
            self.close()

        connect(self, destination, passphrase, done)


class CloudPrefs:
    """Builds the Cloud page of the preferences."""

    def __init__(self, dialog):
        self.dialog = dialog
        self.app = dialog.app
        self.db = dialog.db

    def page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_('Cloud'),
                                   icon_name='network-server-symbolic')
        page.add(Adw.PreferencesGroup(description=_(
            'A copy of the projects on a server of yours, sent during '
            'the reportage, so that the disk you carry is not the only '
            'one, and the synchronisation of your computers through it. '
            'Each project chooses its server in its Cloud tab.')))
        self.servers = Adw.PreferencesGroup(title=_('Servers'))
        add = Gtk.Button(icon_name='list-add-symbolic',
                         tooltip_text=_('Add a Server'),
                         css_classes=['flat'], valign=Gtk.Align.CENTER)
        add.connect('clicked', lambda _b: ServerDialog(
            self.app, self._added).present(self.dialog))
        self.servers.set_header_suffix(add)
        page.add(self.servers)
        self._rows: list[Gtk.Widget] = []
        self._show_servers()

        sending = Adw.PreferencesGroup(title=_('Sending'))
        metered = Adw.SwitchRow(
            title=_('Also on Metered Connections'),
            subtitle=_('A phone’s hotspot, a satellite link: they may '
                       'cost a lot'),
            active=self.db.get_setting('cloud_metered', '0') == '1')
        metered.connect('notify::active', lambda r, _p: (
            self.db.set_setting('cloud_metered',
                                '1' if r.get_active() else '0'),
            self.app.cloud.soon()))
        sending.add(metered)
        limit = Adw.ComboRow(title=_('Speed Limit'), model=Gtk.StringList.new(
            [limit_label(value) for value in LIMITS]))
        current = self.app.cloud.limit
        limit.set_selected(LIMITS.index(current) if current in LIMITS else 0)
        limit.connect('notify::selected', lambda r, _p: self.db.set_setting(
            'cloud_limit', str(LIMITS[r.get_selected()])))
        sending.add(limit)
        page.add(sending)
        return page

    def _show_servers(self) -> None:
        for row in self._rows:
            self.servers.remove(row)
        self._rows = []
        destinations = self.app.cloud.destinations()
        if not destinations:
            row = Adw.ActionRow(title=_('No server yet'),
                                css_classes=['dim-label'])
            self.servers.add(row)
            self._rows.append(row)
        for destination in destinations:
            row = Adw.ActionRow(title=destination.name, use_markup=False,
                                subtitle=destination.uri,
                                subtitle_selectable=True)
            row.add_prefix(Gtk.Image(
                icon_name='channel-secure-symbolic' if destination.encrypt
                else 'channel-insecure-symbolic',
                tooltip_text=_('Encrypted') if destination.encrypt
                else _('Not encrypted')))
            if not destination.encrypt:
                here = self.app.cloud.mirror_folder(destination)
                row.set_subtitle(destination.uri + '\n' + (
                    _('On this computer: %s') % here if here else
                    _('Mirror: tell where it is on this computer to find '
                      'its media here')))
                local = Gtk.Button(icon_name='folder-open-symbolic',
                                   tooltip_text=_('Where This Mirror Is on '
                                                  'This Computer'),
                                   valign=Gtk.Align.CENTER,
                                   css_classes=['flat'])
                local.connect('clicked', lambda _b, d=destination:
                              self._choose_local(d))
                row.add_suffix(local)
            if destination.encrypt and not lookup_passphrase(destination):
                key = Gtk.Button(label=_('Passphrase…'),
                                 valign=Gtk.Align.CENTER)
                key.connect('clicked', lambda _b, d=destination:
                            ServerDialog(self.app, self._added, d).present(
                                self.dialog))
                row.add_suffix(key)
            remove = Gtk.Button(icon_name='user-trash-symbolic',
                                tooltip_text=_('Remove'),
                                valign=Gtk.Align.CENTER,
                                css_classes=['flat'])
            remove.connect('clicked', lambda _b, d=destination:
                           self._remove(d))
            row.add_suffix(remove)
            self.servers.add(row)
            self._rows.append(row)

    def _choose_local(self, destination: Destination) -> None:
        """The folder that holds the mirror on this computer (the one the
        server writes to, or a share of it): Carnet/ is inside."""
        dialog = Gtk.FileDialog(title=_('Folder of the Mirror'))

        def chosen(source, result) -> None:
            try:
                folder = Path(source.select_folder_finish(result).get_path())
            except GLib.Error:
                return
            if folder.name == cloud.ROOT:
                folder = folder.parent
            linked = self.app.cloud.set_mirror_folder(destination,
                                                      str(folder))
            self._show_servers()
            self.dialog.add_toast(Adw.Toast(title=ngettext(
                'The media of %d project are found there',
                'The media of %d projects are found there', linked)
                % linked if linked else _('Mirror folder set')))

        dialog.select_folder(self.dialog.get_root(), None, chosen)

    def _servers_changed(self) -> None:
        refill = getattr(self.dialog, 'fill_sync_servers', None)
        if refill is not None:
            refill()

    def _added(self, destination: Destination) -> None:
        destinations = [d for d in self.app.cloud.destinations()
                        if d.id != destination.id] + [destination]
        cloud.save_destinations(self.db, destinations)
        self._show_servers()
        self._servers_changed()
        self.app.cloud.soon()

    def _remove(self, destination: Destination) -> None:
        def remove() -> None:
            cloud.save_destinations(self.db, [
                d for d in self.app.cloud.destinations()
                if d.id != destination.id])
            forget_passphrase(destination)
            if self.db.get_setting('sync_destination') == destination.id:
                self.app.sync.set_destination('')
            self._show_servers()
            self._servers_changed()

        confirm(self.dialog, _('Remove %s?') % destination.name,
                _('Carnet stops sending to it. What it holds stays there.'),
                _('Remove'), remove)
