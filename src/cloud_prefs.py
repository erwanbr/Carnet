# cloud_prefs.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Preferences › Cloud: servers, and synchronising the computers.

Two kinds of servers, chosen by what they are rather than how they
work: one of the reporter's computers or NAS (a mirror, readable, which
also carries the synchronisation and brings the media home), or a
server of someone else (a hosting service: everything encrypted).

Adding a server connects to it once, interactively (GNOME asks for the
password, offers to remember it, shows an unknown server's identity):
afterwards Carnet connects alone. The passphrase of an encrypted server
is kept in GNOME's keyring; given on a second computer, it is checked
against what the first one sent. A mirror that is a folder of this
computer is known to be here: its media are used as they are.
"""

from __future__ import annotations

import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path
from uuid import uuid4

from gi.repository import Adw, Gio, GLib, Gtk

from . import cloud, cloud_sync
from .agency_prefs import AgenciesGroup
from .cloud import MINIMUM_PASSPHRASE, CloudError, Destination
from .cloud_service import (LIMITS, NO_FOLDER, NOT_KNOWN,
                            forget_passphrase, lookup_passphrase,
                            store_passphrase)
from .sync import device_id, device_name, host_name, list_devices
from .widgets import confirm


def N_(message: str) -> str:  # noqa: N802
    """Marks a string to translate where it is shown."""
    return message


def limit_label(limit: int) -> str:
    if not limit:
        return _('No limit')
    return _('%s per second') % GLib.format_size(limit)


def connect(parent: Gtk.Widget, destination: Destination,
            passphrase: str, on_done, find: bool = False) -> None:
    """Connect interactively, then check (or set up) the passphrase in a
    thread; `on_done(error, told)` in the main thread.

    With `find`, the destination is a computer's address without its
    folder: once connected, Carnet looks there for the folder (see
    `cloud.find_mirror`) and sets it in `destination.uri`; `told` is
    whether a Carnet of that computer told it."""
    root = destination.root
    operation = Gtk.MountOperation(parent=parent.get_root())
    found = {'told': False}

    def checked(error: str) -> bool:
        on_done(error, found['told'])
        return GLib.SOURCE_REMOVE

    def check() -> None:
        error = ''
        try:
            cloud.mount(root)
            if find:
                folder, found['told'], destination.sync = cloud.find_told(
                    Gio.File.new_for_uri(destination.uri))
                if not folder:
                    raise CloudError(_(
                        'Carnet cannot tell which folder to use on this '
                        'computer: give it in Another address '
                        '(sftp://computer/folder).'))
                destination.uri = cloud.with_folder(destination.uri,
                                                    folder)
            cloud.open_keys(destination, passphrase, create=True)
            if destination.hidden:      # made only by the Carnet there
                cloud.require_mirror(destination)
            elif not destination.encrypt:   # in the folder found, if any
                cloud._make_dirs(destination.root, None)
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
                on_done(error.message, False)
                return
        threading.Thread(target=check, daemon=True).start()

    if root.get_uri_scheme() == 'file':
        threading.Thread(target=check, daemon=True).start()
    else:
        root.mount_enclosing_volume(Gio.MountMountFlags.NONE, operation,
                                    None, mounted)


def should_sync_through(db, destination: Destination) -> bool:
    """Whether the computers start synchronising through a server just
    added: one of the person's own (a mirror), when none was chosen and
    the synchronisation was never turned off."""
    return (not destination.encrypt
            and not db.get_setting('sync_destination')
            and db.get_setting('sync_auto') != '0')


# Where a server is, as people say it (a scheme of GIO, or a folder).
PLACES = (
    ('file', N_('An external drive, or a folder here')),
    ('sftp', N_('Another computer (SSH)')),
    ('davs', N_('Nextcloud, WebDAV')),
    ('smb', N_('A Windows share, a NAS (Samba)')),
    ('ftp', N_('FTP')),
    ('', N_('Another address')),
)


def when_text(stamp: str) -> str:
    """'3 Dec 2026, 14:48' of an ISO UTC time ('' if none)."""
    from datetime import datetime
    try:
        moment = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    except ValueError:
        return ''
    return moment.astimezone().strftime('%x %H:%M')


class ServerDialog(Adw.Dialog):
    """Add a server: what it is (mine, or someone else's), where it is,
    and for someone else's, the passphrase. With a destination, only its
    passphrase (on a second computer)."""

    def __init__(self, app, on_added, destination: Destination | None = None):
        super().__init__(title=_('Passphrase') if destination
                         else _('Add a server'), content_width=480)
        self.app = app
        self.on_added = on_added
        self.existing = destination
        self.folder = ''
        page = Adw.PreferencesPage()

        kind = Adw.PreferencesGroup(title=_('What is it?'))
        self.mine = Gtk.CheckButton(active=True)
        self.theirs = Gtk.CheckButton(group=self.mine)
        for check, title, subtitle in (
                (self.mine, _('One of my computers, or my NAS'),
                 _('A mirror: your media as they are, found by Carnet on '
                   'your other computer; it also synchronises them')),
                (self.theirs, _('A server of someone else'),
                 _('A hosting service: everything is encrypted, it can '
                   'read nothing'))):
            row = Adw.ActionRow(title=title, subtitle=subtitle,
                                activatable_widget=check)
            row.add_prefix(check)
            kind.add(row)
        self.theirs.connect('toggled', lambda *_a: self._on_kind())
        self.mine.connect('toggled', lambda *_a: self._check())
        page.add(kind)

        where = Adw.PreferencesGroup(title=_('Where is it?'))
        self.name_row = Adw.EntryRow(title=_('Name'))
        self.place_row = Adw.ComboRow(
            title=_('It is'), model=Gtk.StringList.new(
                [_(label) for _s, label in PLACES]))
        self.place_row.set_selected(1)
        self.folder_row = Adw.ActionRow(title=_('Drive or folder'),
                                        activatable=True)
        self.folder_row.add_suffix(Gtk.Image(
            icon_name='folder-open-symbolic'))
        self.folder_row.connect('activated', lambda _r: self._choose())
        self.host_row = Adw.EntryRow(title=_('Address of the computer'))
        self.user_row = Adw.EntryRow(title=_('User'))
        # Not asked over SSH: Carnet finds the folder there.
        self.path_row = Adw.EntryRow(title=_('Folder on the server'))
        self.uri_row = Adw.EntryRow(title=_('Address (sftp://…)'))
        for row in (self.name_row, self.place_row, self.folder_row,
                    self.host_row, self.user_row, self.path_row,
                    self.uri_row):
            where.add(row)
        page.add(where)
        self.where = where

        secret = Adw.PreferencesGroup(
            title=_('Passphrase'),
            description=_('Without it nobody, you included, can read the '
                          'copies: write it down somewhere safe.'))
        self.pass_row = Adw.PasswordEntryRow(title=_('Passphrase'))
        self.again_row = Adw.PasswordEntryRow(title=_('Passphrase again'))
        secret.add(self.pass_row)
        secret.add(self.again_row)
        page.add(secret)
        self.secret = secret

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
        self.place_row.connect('notify::selected', lambda *_a: self._check())
        for row in (self.name_row, self.host_row, self.path_row,
                    self.uri_row, self.pass_row, self.again_row):
            row.connect('changed', lambda *_a: self._check())
        if destination is not None:          # only its passphrase
            kind.set_visible(False)
            where.set_visible(False)
            secret.set_description(_('The passphrase given on the other '
                                     'computer, for %s.') % destination.name)
        self._check()

    def _on_kind(self) -> None:
        """Someone else's server is most often a Nextcloud; one's own
        computer, reached over SSH."""
        usual = {False: 1, True: 2}
        theirs = self.theirs.get_active()
        if self.place_row.get_selected() == usual[not theirs]:
            self.place_row.set_selected(usual[theirs])
        self._check()

    def _scheme(self) -> str:
        return PLACES[self.place_row.get_selected()][0]

    def _choose(self) -> None:
        dialog = Gtk.FileDialog(title=_('Drive or folder for the copies'))

        def chosen(source, result) -> None:
            try:
                self.folder = source.select_folder_finish(result).get_path()
            except GLib.Error:
                return
            self.folder_row.set_subtitle(self.folder)
            self._check()

        dialog.select_folder(self.get_root(), None, chosen)

    def _uri(self) -> str:
        scheme = self._scheme()
        if scheme == 'file':
            return Path(self.folder).as_uri() if self.folder else ''
        if not scheme:
            return self.uri_row.get_text().strip()
        host = self.host_row.get_text().strip()
        if not host:
            return ''
        return cloud.make_uri(scheme, host, 0,
                              self.user_row.get_text().strip(),
                              '' if scheme == 'sftp'
                              else self.path_row.get_text())

    def _check(self) -> bool:
        encrypt = self.theirs.get_active() if self.existing is None \
            else self.existing.encrypt
        scheme = self._scheme()
        self.folder_row.set_visible(scheme == 'file')
        for row in (self.host_row, self.user_row):
            row.set_visible(scheme not in ('file', ''))
        self.path_row.set_visible(scheme not in ('file', '', 'sftp'))
        # A Windows share's address begins with the share's name.
        self.path_row.set_title(_('Share and folder') if scheme == 'smb'
                                else _('Folder on the server'))
        self.uri_row.set_visible(scheme == '')
        self.host_row.set_title(_('Address of the computer')
                                if scheme == 'sftp'
                                else _('Address of the server'))
        self.secret.set_visible(encrypt)
        self.again_row.set_visible(self.existing is None)
        passphrase = self.pass_row.get_text()
        problem = ''
        missing = self.existing is None and not self._uri()
        if missing:
            pass                        # the button says it: greyed
        elif encrypt and len(passphrase) < MINIMUM_PASSPHRASE:
            problem = _('The passphrase needs at least %d characters.') \
                % MINIMUM_PASSPHRASE
        elif encrypt and self.existing is None and \
                passphrase != self.again_row.get_text():
            problem = _('The two passphrases differ.')
        self.status.set_text(problem)
        self.button.set_sensitive(not problem and not missing)
        return not problem

    def _connect(self) -> None:
        if not self._check():
            return
        destination = self.existing or Destination(
            uuid4().hex, self.name_row.get_text().strip()
            or self.host_row.get_text().strip()
            or Path(self.folder).name or self._uri(),
            self._uri(), self.theirs.get_active())
        passphrase = self.pass_row.get_text()
        local = self.folder if self.existing is None and \
            self._scheme() == 'file' and not destination.encrypt else ''
        # Over SSH, the folder is found there (to choose one: Another
        # address, sftp://…/folder).
        find = self.existing is None and self._scheme() == 'sftp'
        self.button.set_sensitive(False)
        self.status.set_text(_('Connecting…'))

        def done(error: str, told: bool) -> None:
            if error:
                if find:            # tried again: found again
                    destination.uri = self._uri()
                self.status.set_text(error)
                self.button.set_sensitive(True)
                return
            if destination.encrypt:
                store_passphrase(destination, passphrase)
            self.on_added(destination, local,
                          cloud.remote_path(Gio.File.new_for_uri(
                              destination.uri)) if find else '', told)
            self.close()

        connect(self, destination, passphrase, done, find)


class CloudPrefs:
    """Builds the Cloud page of the preferences."""

    def __init__(self, dialog):
        self.dialog = dialog
        self.app = dialog.app
        self.db = dialog.db
        self._server_rows: list[Gtk.Widget] = []
        self._device_rows: list[Gtk.Widget] = []
        self._devices: list[tuple[str, str]] = []
        self._ids: list[str] = []
        self._waiting_row: Gtk.Widget | None = None
        self._placing_handler = 0
        self._loading = False

    # -- the page ---------------------------------------------------------

    def page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_('Cloud'),
                                   icon_name='network-server-symbolic')
        self.servers = Adw.PreferencesGroup(title=_('Servers'))
        add = Gtk.Button(icon_name='list-add-symbolic',
                         tooltip_text=_('Add a server'),
                         css_classes=['flat'], valign=Gtk.Align.CENTER)
        add.connect('clicked', lambda _b: ServerDialog(
            self.app, self._added).present(self.dialog))
        self.servers.set_header_suffix(add)
        page.add(self.servers)
        page.add(self._sync_group())
        page.add(self._connection_group())
        page.add(AgenciesGroup(self.dialog))
        self.show()
        return page

    def _sync_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_('My computers'))
        self.sync_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.sync_switch.connect('notify::active',
                                 lambda *_a: self._on_sync())
        self.spinner = Adw.Spinner(visible=False)
        self.now_button = Gtk.Button(icon_name='view-refresh-symbolic',
                                     tooltip_text=_('Synchronise now'),
                                     valign=Gtk.Align.CENTER,
                                     css_classes=['flat'])
        self.now_button.connect('clicked', lambda _b: self.app.sync.run())
        self.sync_row = Adw.ActionRow(title=_('Synchronise'),
                                      use_markup=False,
                                      activatable_widget=self.sync_switch)
        for suffix in (self.spinner, self.now_button, self.sync_switch):
            self.sync_row.add_suffix(suffix)
        group.add(self.sync_row)
        self.through_row = Adw.ComboRow(title=_('Through'))
        self.through_row.connect('notify::selected',
                                 lambda *_a: self._on_through())
        group.add(self.through_row)
        # This computer among the others, then (`_show_devices`) those.
        self.own_row = Adw.ActionRow(title=device_name(self.db),
                                     subtitle=_('This computer'),
                                     use_markup=False)
        self.own_row.add_prefix(Gtk.Image(icon_name='computer-symbolic'))
        rename = Gtk.Button(icon_name='document-edit-symbolic',
                            tooltip_text=_('Name of this computer'),
                            valign=Gtk.Align.CENTER, css_classes=['flat'])
        rename.connect('clicked', lambda _b: self._rename())
        self.own_row.add_suffix(rename)
        group.add(self.own_row)
        self.thumbs_row = Adw.SwitchRow(
            title=_('Send the thumbnails too'),
            active=self.db.get_setting('sync_thumbnails') == '1')
        self.thumbs_row.connect(
            'notify::active', lambda r, _p: self.db.set_setting(
                'sync_thumbnails', '1' if r.get_active() else '0'))
        group.add(self.thumbs_row)
        self.sync_group = group
        return group

    def _connection_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_('Connection'))
        metered = Adw.SwitchRow(
            title=_('Also on metered connections'),
            active=self.db.get_setting('cloud_metered', '0') == '1')
        metered.connect('notify::active', lambda r, _p: (
            self.db.set_setting('cloud_metered',
                                '1' if r.get_active() else '0'),
            self.app.cloud.soon()))
        group.add(metered)
        limit = Adw.ComboRow(title=_('Speed limit'), model=Gtk.StringList.new(
            [limit_label(value) for value in LIMITS]))
        current = self.app.cloud.limit
        limit.set_selected(LIMITS.index(current) if current in LIMITS else 0)
        limit.connect('notify::selected', lambda r, _p: self.db.set_setting(
            'cloud_limit', str(LIMITS[r.get_selected()])))
        group.add(limit)
        return group

    # -- showing ----------------------------------------------------------

    def show(self) -> None:
        self._show_servers()
        self._show_sync()

    def _describe(self, destination: Destination) -> str:
        if destination.encrypt:
            return _('Encrypted · %s') % cloud.short_address(destination.uri)
        here = self.app.cloud.mirror_folder(destination)
        if here:
            return _('Mirror · on this computer: %s') % here
        return _('Mirror · %s') % cloud.short_address(destination.uri)

    def _show_servers(self) -> None:
        for row in self._server_rows:
            self.servers.remove(row)
        self._server_rows = []
        destinations = self.app.cloud.destinations()
        if not destinations:
            row = Adw.ActionRow(
                title=_('No server yet'),
                subtitle=_('One of your computers, your NAS, or a hosting '
                           'service: add it with +'))
            self.servers.add(row)
            self._server_rows.append(row)
        for destination in destinations:
            row = Adw.ActionRow(title=destination.name, use_markup=False,
                                subtitle=self._describe(destination),
                                tooltip_text=destination.uri,
                                subtitle_lines=2)
            row.add_prefix(Gtk.Image(
                icon_name='channel-secure-symbolic' if destination.encrypt
                else 'folder-remote-symbolic'))
            if destination.encrypt and not lookup_passphrase(destination):
                key = Gtk.Button(label=_('Passphrase…'),
                                 valign=Gtk.Align.CENTER)
                key.connect('clicked', lambda _b, d=destination:
                            ServerDialog(self.app, self._added, d).present(
                                self.dialog))
                row.add_suffix(key)
            # A mirror reached by the network that may also be a folder
            # here (a NAS mounted on this computer). Not over SSH: the
            # computer sent to finds it alone.
            if not destination.encrypt and \
                    not destination.uri.startswith(('file:', 'sftp:')):
                here = Gtk.Button(icon_name='folder-open-symbolic',
                                  valign=Gtk.Align.CENTER,
                                  css_classes=['flat'],
                                  tooltip_text=_('This mirror is also a '
                                                 'folder of this computer…'))
                here.connect('clicked', lambda _b, d=destination:
                             self._choose_local(d))
                row.add_suffix(here)
            remove = Gtk.Button(icon_name='user-trash-symbolic',
                                tooltip_text=_('Remove'),
                                valign=Gtk.Align.CENTER,
                                css_classes=['flat'])
            remove.connect('clicked', lambda _b, d=destination:
                           self._remove(d))
            row.add_suffix(remove)
            self.servers.add(row)
            self._server_rows.append(row)
        self._waiting_row = None        # removed with the others
        self.show_waiting()

    def show_waiting(self) -> None:
        """Media another computer sent that wait in the mirror here, not
        placed in this computer's folders, and why: shown, updated, or
        taken away when nothing waits any more."""
        if self._waiting_row is not None:
            self.servers.remove(self._waiting_row)
            self._server_rows.remove(self._waiting_row)
            self._waiting_row = None
        waiting = getattr(self.app.cloud, 'waiting', None) or {}
        count = sum(waiting.values())
        if not count:
            return
        reasons = []
        if waiting.get(NO_FOLDER):
            reasons.append(_('the folder of their kind is not there (a disk '
                             'unplugged?)'))
        if waiting.get(NOT_KNOWN):
            reasons.append(_('their project has not reached this computer '
                             'yet'))
        row = Adw.ActionRow(
            title=ngettext('%d media received waits to be filed',
                           '%d media received wait to be filed', count)
            % count, subtitle='; '.join(reasons), subtitle_lines=2)
        row.add_prefix(Gtk.Image(icon_name='dialog-warning-symbolic'))
        self.servers.add(row)
        self._server_rows.append(row)
        self._waiting_row = row

    def follow(self) -> None:
        """Follow the placing of the media received while the page is
        shown (`unfollow` when it goes)."""
        if not self._placing_handler:
            self._placing_handler = self.app.cloud.connect(
                'placing-changed', self._on_placing)

    def unfollow(self) -> None:
        if self._placing_handler:
            self.app.cloud.disconnect(self._placing_handler)
            self._placing_handler = 0

    def _on_placing(self, _service) -> None:
        # Gone with its window without being closed: let go, untouched.
        if self.servers.get_root() is None:
            self.unfollow()
            return
        self.show_waiting()

    def _show_sync(self) -> None:
        destinations = self.app.cloud.destinations()
        service = self.app.sync
        current = service.destination
        self._loading = True
        self.sync_switch.set_active(current is not None
                                    and service.automatic)
        self.sync_row.set_sensitive(bool(destinations))
        self._ids = [d.id for d in destinations]
        self.through_row.set_model(Gtk.StringList.new(
            [d.name for d in destinations]))
        if current is not None and current.id in self._ids:
            self.through_row.set_selected(self._ids.index(current.id))
        self._loading = False
        on = self.sync_switch.get_active()
        self.through_row.set_visible(on and len(destinations) > 1)
        self.own_row.set_visible(on)
        self.thumbs_row.set_visible(on)
        self.show_status()

    def show_status(self) -> None:
        service = self.app.sync
        on = self.sync_switch.get_active()
        self.spinner.set_visible(on and service.running)
        self.now_button.set_visible(on and not service.running)
        error = on and not service.running and service.last_error
        # Never why it is off: a border vault must not be told here.
        if not self._ids:
            text = _('Add a server first')
        elif not on:
            text = _('Off: only the media are still sent')
        elif service.running:
            text = _('Synchronising…')
        elif error:
            text = _('Failed: %s') % error
        else:
            last = when_text(self.db.get_setting('last_sync'))
            text = _('Last: %s') % last if last else _('Never')
        self.sync_row.set_subtitle(text)
        if error:
            self.sync_row.add_css_class('error')
        else:
            self.sync_row.remove_css_class('error')
        self._show_devices(on)

    def _show_devices(self, on: bool) -> None:
        """The other computers, under this one."""
        destination = self.app.sync.destination
        devices = [(device.name, when_text(device.written_at) or '—')
                   for device in list_devices(
                       cloud_sync.cache_dir(destination),
                       device_id(self.db))
                   ] if on and destination is not None else []
        if devices == self._devices:
            return
        self._devices = devices
        for row in (*self._device_rows, self.thumbs_row):
            self.sync_group.remove(row)
        self._device_rows = []
        for name, when in devices:
            row = Adw.ActionRow(title=name, use_markup=False,
                                subtitle=_('Last change sent: %s') % when)
            row.add_prefix(Gtk.Image(icon_name='computer-symbolic'))
            self.sync_group.add(row)
            self._device_rows.append(row)
        self.sync_group.add(self.thumbs_row)        # stays the last

    # -- changes ----------------------------------------------------------

    def _on_sync(self) -> None:
        if self._loading:
            return
        service = self.app.sync
        if self.sync_switch.get_active():
            ids = self._ids
            if not ids:
                return
            current = service.destination
            # A mirror first: the media come home too.
            mirrors = [d.id for d in self.app.cloud.destinations()
                       if not d.encrypt]
            uid = current.id if current is not None else (
                mirrors[0] if mirrors else ids[0])
            service.set_destination(uid)
            service.set_automatic(True)
            service.run()
        else:
            service.set_automatic(False)
        self._show_sync()

    def _on_through(self) -> None:
        if self._loading or not self._ids:
            return
        self.app.sync.set_destination(
            self._ids[self.through_row.get_selected()])
        self.app.sync.run()
        self._show_sync()

    def _rename(self) -> None:
        """The name the other computers see; that of the computer itself
        when emptied."""
        dialog = Adw.AlertDialog(heading=_('Name of this computer'))
        entry = Adw.EntryRow(title=_('Name'), activates_default=True)
        entry.set_text(device_name(self.db))
        reset = Gtk.Button(icon_name='edit-undo-symbolic',
                           valign=Gtk.Align.CENTER, css_classes=['flat'],
                           tooltip_text=_('Use the computer’s name (%s)')
                           % host_name())
        reset.connect('clicked', lambda _b: entry.set_text(host_name()))
        entry.add_suffix(reset)
        box = Adw.PreferencesGroup()
        box.add(entry)
        dialog.set_extra_child(box)
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('save', _('Save'))
        dialog.set_response_appearance('save',
                                       Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response('save')
        dialog.connect('response', lambda _d, response: (
            self.save_name(entry.get_text()) if response == 'save'
            else None))
        dialog.present(self.dialog)

    def save_name(self, name: str) -> None:
        name = name.strip()
        self.db.set_setting('device_name',
                            '' if name == host_name() else name)
        self.own_row.set_title(device_name(self.db))

    def _choose_local(self, destination: Destination) -> None:
        """A mirror reached by the network that is also a folder here
        (a NAS mounted on this computer): its media are used as they
        are."""
        dialog = Gtk.FileDialog(title=_('Folder of the mirror'))

        def chosen(source, result) -> None:
            try:
                folder = Path(source.select_folder_finish(result).get_path())
            except GLib.Error:
                return
            if folder.name == cloud.ROOT:
                folder = folder.parent
            linked = self.app.cloud.set_mirror_folder(destination,
                                                      str(folder))
            self.show()
            if linked:
                self.dialog.add_toast(Adw.Toast(title=ngettext(
                    'The media of %d project are found there',
                    'The media of %d projects are found there', linked)
                    % linked))

        dialog.select_folder(self.dialog.get_root(), None, chosen)

    def _added(self, destination: Destination, local: str = '',
               found: str = '', told: bool = False) -> None:
        known = self.app.cloud.destinations()
        new = all(d.id != destination.id for d in known)
        destinations = [d for d in known
                        if d.id != destination.id] + [destination]
        cloud.save_destinations(self.db, destinations)
        if new and should_sync_through(self.db, destination):
            # One of my computers: they synchronise through it, with
            # nothing more to do (the other one adopts it alone).
            self.app.sync.set_destination(destination.id)
            self.app.sync.set_automatic(True)
            self.app.sync.run()
        if local:                       # the mirror is a folder here
            self.app.cloud.set_mirror_folder(destination, local)
        else:
            self.app.cloud.tell_where()
        if found:                       # the folder there, found alone
            self.dialog.add_toast(Adw.Toast(
                title=(_('Folder given by Carnet there: %s') if told
                       else _('No Carnet there: your home folder, %s'))
                % found, timeout=8))
        self.show()
        self.app.cloud.soon()

    def _remove(self, destination: Destination) -> None:
        def remove() -> None:
            cloud.save_destinations(self.db, [
                d for d in self.app.cloud.destinations()
                if d.id != destination.id])
            forget_passphrase(destination)
            if self.db.get_setting('sync_destination') == destination.id:
                self.app.sync.set_destination('')
            self.app.cloud.tell_where()
            self.show()

        confirm(self.dialog, _('Remove %s?') % destination.name,
                _('Carnet stops using it. What it holds stays there.'),
                _('Remove'), remove)
