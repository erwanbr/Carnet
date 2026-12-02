# preferences.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The preferences dialog: where the data is, and synchronisation."""

from __future__ import annotations

import socket
import threading
from datetime import datetime
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from .dates import format_date
from .sync import (SyncError, check_folder, device_id, device_name,
                   list_devices, sync_folder)

SYNCTHING_ADDRESS = ('127.0.0.1', 8384)
SYNCTHING_URL = 'http://127.0.0.1:8384'
SYNCTHING_DOWNLOAD = 'https://syncthing.net/downloads/'
SYNCTHINGY = 'https://flathub.org/apps/com.github.zocker_160.SyncThingy'


def _folder_size(folder: Path) -> int:
    total = 0
    for path in folder.rglob('*'):
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            pass
    return total


def when_text(stamp: str) -> str:
    """'2 déc. 2026, 14:05' from a UTC time as stored."""
    try:
        moment = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    except ValueError:
        return ''
    moment = moment.astimezone()
    return f'{format_date(moment.date())}, {moment:%H:%M}'


def _launch(widget: Gtk.Widget, uri: str) -> None:
    Gtk.UriLauncher.new(uri).launch(widget.get_root(), None, None)


class PreferencesDialog(Adw.PreferencesDialog):
    """General (data folder) and Synchronisation pages."""

    def __init__(self, app, **kwargs):
        super().__init__(search_enabled=False, **kwargs)
        self.app = app
        self.db = app.db
        self.add(self._general_page())
        self.sync_page_widget = self._sync_page()
        self.add(self.sync_page_widget)
        self._handlers = [
            app.sync.connect('started', lambda *_a: self._show_status()),
            app.sync.connect('finished', lambda *_a: self._show_status()),
        ]
        self.connect('closed', self._on_closed)
        self._show_status()
        self._detect_syncthing()

    def _on_closed(self, _dialog) -> None:
        for handler in self._handlers:
            self.app.sync.disconnect(handler)
        self._save_name()

    # -- general ----------------------------------------------------------

    def _general_page(self) -> Adw.PreferencesPage:
        data_dir = self.db.path.parent if self.db.path else None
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
            open_button.connect('clicked', lambda _btn: self._open_folder(
                data_dir))
            folder_row.add_suffix(open_button)
        data.add(folder_row)
        if data_dir is not None and data_dir.is_dir():
            data.add(Adw.ActionRow(
                title=_('Space Used'), css_classes=['property'],
                subtitle=GLib.format_size(_folder_size(data_dir))))
        page.add(data)
        return page

    def _open_folder(self, folder: Path) -> None:
        Gtk.FileLauncher.new(Gio.File.new_for_path(str(folder))).launch(
            self.get_root(), None, None)

    # -- synchronisation --------------------------------------------------

    def _sync_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_('Synchronisation'),
                                   icon_name='mail-send-receive-symbolic')

        intro = Adw.PreferencesGroup(description=_(
            'Work on the same reportages from several computers: a laptop '
            'in the field, a desktop back home. Carnet writes what changes '
            'into a shared folder that a tool such as Syncthing copies '
            'between them, and merges what the others wrote. Every '
            'computer can edit everything; when the same note is changed '
            'on two of them, both versions are kept.'))
        page.add(intro)

        machine = Adw.PreferencesGroup(title=_('This Computer'))
        self.name_row = Adw.EntryRow(title=_('Name Shown to the Others'))
        self.name_row.set_text(device_name(self.db))
        self.name_row.connect('apply', lambda _row: self._save_name())
        self.name_row.set_show_apply_button(True)
        machine.add(self.name_row)
        page.add(machine)

        shared = Adw.PreferencesGroup(title=_('Shared Folder'))
        self.folder_row = Adw.ActionRow(title=_('Folder'), use_markup=False,
                                        activatable=True,
                                        subtitle_selectable=True)
        self.folder_row.add_suffix(Gtk.Image(
            icon_name='folder-open-symbolic'))
        self.folder_row.connect('activated',
                                lambda _row: self._choose_folder())
        shared.add(self.folder_row)
        self.auto_row = Adw.SwitchRow(
            title=_('Synchronise Automatically'),
            subtitle=_('When Carnet starts, every minute, and when it '
                       'quits'))
        self.auto_row.set_active(self.db.get_setting('sync_auto') == '1')
        self.auto_row.connect('notify::active', self._on_auto)
        shared.add(self.auto_row)
        self.status_row = Adw.ActionRow(title=_('Last Synchronisation'),
                                        use_markup=False,
                                        css_classes=['property'])
        self.spinner = Adw.Spinner(visible=False)
        self.sync_button = Gtk.Button(label=_('Synchronise Now'),
                                      valign=Gtk.Align.CENTER)
        self.sync_button.connect('clicked', lambda _b: self.app.sync.run())
        self.status_row.add_suffix(self.spinner)
        self.status_row.add_suffix(self.sync_button)
        shared.add(self.status_row)
        page.add(shared)

        self.devices = Adw.PreferencesGroup(title=_('Other Computers'))
        page.add(self.devices)
        self._device_rows: list[Gtk.Widget] = []

        guide = Adw.PreferencesGroup(
            title=_('Setting Up Syncthing'),
            description=_('Syncthing copies a folder between your computers, '
                          'directly, over the local network or the '
                          'internet, without any account or cloud. Do this '
                          'once on each computer.'))
        self.syncthing_row = Adw.ActionRow(
            title=_('Syncthing on This Computer'), use_markup=False,
            subtitle=_('Looking for it…'))
        self.open_syncthing = Gtk.Button(label=_('Open Syncthing'),
                                         valign=Gtk.Align.CENTER,
                                         visible=False)
        self.open_syncthing.connect(
            'clicked', lambda _b: _launch(self, SYNCTHING_URL))
        self.get_syncthing = Gtk.Button(label=_('Get Syncthing'),
                                        valign=Gtk.Align.CENTER,
                                        visible=False)
        self.get_syncthing.connect(
            'clicked', lambda _b: _launch(self, SYNCTHINGY))
        self.syncthing_row.add_suffix(self.open_syncthing)
        self.syncthing_row.add_suffix(self.get_syncthing)
        guide.add(self.syncthing_row)
        steps = (
            (_('Install Syncthing'),
             _('On each computer. On GNOME, the simplest is SyncThingy from '
               'Flathub, which keeps Syncthing running in the background. '
               'On Debian: sudo apt install syncthing, then start it with '
               'systemctl --user enable --now syncthing.')),
            (_('Introduce the computers to each other'),
             _('Open Syncthing (it opens in a web browser, at '
               '127.0.0.1:8384). On one computer, Actions › Show ID gives '
               'its identity; on the other, Add Remote Device and paste '
               'it. Accept the request on the first one.')),
            (_('Share a folder'),
             _('Create an empty folder, for example “Carnet-Sync” in your '
               'home folder, then in Syncthing Add Folder with that path '
               'and, in its Sharing tab, tick the other computer. Accept '
               'it on the other computer, at the place you prefer.')),
            (_('Choose it in Carnet'),
             _('Above, on each computer, choose that folder and switch on '
               'automatic synchronisation. That is all.')),
        )
        for number, (title, text) in enumerate(steps, start=1):
            row = Adw.ExpanderRow(title=f'{number}. {title}',
                                  use_markup=False)
            row.add_row(Gtk.Label(label=text, wrap=True, xalign=0,
                                  selectable=True, margin_top=12,
                                  margin_bottom=12, margin_start=12,
                                  margin_end=12))
            guide.add(row)
        page.add(guide)

        notes = Adw.PreferencesGroup(
            title=_('Good to Know'),
            description=_(
                'Never share Carnet’s own data folder: only the folder '
                'chosen above. Photos and videos are not copied by Carnet: '
                'their descriptions, tags and people are, and each '
                'computer links them to where it keeps them (Media › Link '
                'Media…), for instance a NAS. The computers do not need to '
                'be on at the same time: each one picks up what changed '
                'the next time it synchronises.'))
        page.add(notes)
        get = Adw.ActionRow(title=_('Syncthing Website'), activatable=True)
        get.add_suffix(Gtk.Image(icon_name='adw-external-link-symbolic'))
        get.connect('activated',
                    lambda _r: _launch(self, SYNCTHING_DOWNLOAD))
        notes.add(get)
        return page

    def _save_name(self) -> None:
        name = self.name_row.get_text().strip()
        if name and name != device_name(self.db):
            self.db.set_setting('device_name', name)

    def _choose_folder(self) -> None:
        dialog = Gtk.FileDialog(title=_('Shared Folder'))
        current = sync_folder(self.db)
        if current and Path(current).is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(current))
        dialog.select_folder(self.get_root(), None, self._on_folder_chosen)

    def _on_folder_chosen(self, dialog, result) -> None:
        try:
            folder = dialog.select_folder_finish(result).get_path()
        except GLib.Error:
            return
        try:
            check_folder(folder, self.db)
        except SyncError as error:
            self.add_toast(Adw.Toast(title=str(error)))
            return
        self.db.set_setting('sync_folder', folder)
        self._show_status()
        self.app.sync.start()
        self.app.sync.run()

    def _on_auto(self, row: Adw.SwitchRow, _param) -> None:
        self.app.sync.set_automatic(row.get_active())

    def _show_status(self) -> None:
        folder = sync_folder(self.db)
        self.folder_row.set_subtitle(folder or _('Not chosen yet'))
        self.auto_row.set_sensitive(bool(folder))
        service = self.app.sync
        self.spinner.set_visible(service.running)
        self.sync_button.set_sensitive(bool(folder) and not service.running)
        last = self.db.get_setting('last_sync')
        if service.running:
            text = _('Synchronising…')
        elif service.last_error:
            text = _('Failed: %s') % service.last_error
        elif last:
            text = when_text(last)
            report = service.last_report
            if report is not None and report.conflicts:
                text += ' · ' + _('%d conflict copies of notes made') \
                    % report.conflicts
            if report is not None and report.waiting:
                text += ' · ' + _('some files have not arrived yet')
        else:
            text = _('Never')
        self.status_row.set_subtitle(text)
        if service.last_error:
            self.status_row.add_css_class('error')
        else:
            self.status_row.remove_css_class('error')
        self._show_devices(folder)

    def _show_devices(self, folder: str) -> None:
        for row in self._device_rows:
            self.devices.remove(row)
        self._device_rows = []
        devices = list_devices(folder, device_id(self.db)) if folder else []
        if not devices:
            row = Adw.ActionRow(
                title=_('None yet'), use_markup=False,
                subtitle=_('They appear once they synchronised with the '
                           'shared folder'))
            self.devices.add(row)
            self._device_rows.append(row)
        for device in devices:
            row = Adw.ActionRow(
                title=device.name, use_markup=False,
                subtitle=_('Last change sent: %s')
                % (when_text(device.written_at) or '—'))
            row.add_prefix(Gtk.Image(icon_name='computer-symbolic'))
            self.devices.add(row)
            self._device_rows.append(row)

    def _detect_syncthing(self) -> None:
        def work() -> None:
            try:
                with socket.create_connection(SYNCTHING_ADDRESS,
                                              timeout=0.5):
                    found = True
            except OSError:
                found = False
            GLib.idle_add(self._syncthing_found, found)
        threading.Thread(target=work, daemon=True).start()

    def _syncthing_found(self, found: bool) -> bool:
        self.syncthing_row.set_subtitle(
            _('Running: its settings open in your web browser') if found
            else _('Not detected (not installed, or not running)'))
        self.open_syncthing.set_visible(found)
        self.get_syncthing.set_visible(not found)
        return GLib.SOURCE_REMOVE
