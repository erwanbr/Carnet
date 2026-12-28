# cloud_restore.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Bringing a project back from a server (Projects › Restore From a
Server…): after a lost or seized laptop, on a new computer, or to get
the media of a project on the desk.

The project is merged like a backup (the newest of each record wins);
its media come back into a chosen folder, files already there are kept.
"""

from __future__ import annotations

import sqlite3
import tempfile
import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from . import cloud
from .backup import BackupError
from .border import resume_sync
from .cloud import CloudError, Manifest
from .cloud_service import lookup_passphrase, store_passphrase
from .db import safe_filename
from .trash import bring_back
from .media import (Placement, default_kind_roots, restore_roots,
                    restored_folder, set_restored_roots)


class RestoreDialog(Adw.Dialog):
    """Choose a server, a project on it, and where its media go."""

    def __init__(self, manager, on_done):
        super().__init__(title=_('Restore from a server'),
                         content_width=500, content_height=640)
        self.manager = manager
        self.app = manager.get_application()
        self.on_done = on_done
        self.destinations = self.app.cloud.destinations()
        self.manifests: list[Manifest] = []
        self.keys = None
        self.looked_on = None   # the server they come from
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        self.server_row = Adw.ComboRow(
            title=_('Server'), model=Gtk.StringList.new(
                [d.name for d in self.destinations] or [_('None')]))
        self.server_row.connect('notify::selected',
                                lambda *_a: self._on_server())
        group.add(self.server_row)
        self.pass_row = Adw.PasswordEntryRow(title=_('Passphrase'))
        group.add(self.pass_row)
        look = Adw.ButtonRow(title=_('Look at what it holds'),
                             start_icon_name='system-search-symbolic')
        look.connect('activated', lambda _r: self._look())
        group.add(look)
        page.add(group)
        self.projects = Adw.PreferencesGroup(title=_('Projects'))
        self.choice = Adw.ComboRow(title=_('Project'), sensitive=False,
                                   model=Gtk.StringList.new(['—']))
        self.projects.add(self.choice)
        # The backups of the project kept before (`cloud.VERSIONS`).
        self.version_row = Adw.ComboRow(
            title=_('Version'), sensitive=False,
            model=Gtk.StringList.new([_('The latest')]))
        self.projects.add(self.version_row)
        self.choice.connect('notify::selected',
                            lambda *_a: self._on_project())
        self.media_row = Adw.SwitchRow(title=_('Bring the media back'),
                                       active=True)
        if any(default_kind_roots(self.app.db).values()):
            self.media_row.set_subtitle(_(
                'The kinds with a folder of their own (Preferences › '
                'General) go there'))
        self.projects.add(self.media_row)
        self.folder = Path.home() / _('Carnet – restored')
        self.folder_row = Adw.ActionRow(title=_('Into'),
                                        subtitle=str(self.folder))
        choose = Gtk.Button(icon_name='folder-open-symbolic',
                            valign=Gtk.Align.CENTER, css_classes=['flat'])
        choose.connect('clicked', lambda _b: self._choose())
        self.folder_row.add_suffix(choose)
        if all(default_kind_roots(self.app.db).values()):
            # Every kind goes into its folder of the Preferences.
            self.folder_row.set_sensitive(False)
            self.folder_row.set_subtitle(_('Not needed: every kind has '
                                           'its folder'))
        else:
            self.media_row.bind_property('active', self.folder_row,
                                         'sensitive')
        self.projects.add(self.folder_row)
        page.add(self.projects)
        self.status = Gtk.Label(wrap=True, xalign=0, css_classes=['caption'],
                                margin_start=12, margin_end=12)
        self.button = Gtk.Button(label=_('Bring it back'), sensitive=False,
                                 halign=Gtk.Align.CENTER, margin_bottom=18,
                                 css_classes=['suggested-action', 'pill'])
        self.button.connect('clicked', lambda _b: self._restore())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.append(page)
        box.append(self.status)
        box.append(self.button)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        if not self.destinations:
            self.status.set_text(_('Add the server in Preferences › Cloud '
                                   'first.'))
        self._on_server()

    def _destination(self):
        index = self.server_row.get_selected()
        return self.destinations[index] \
            if 0 <= index < len(self.destinations) else None

    def _on_server(self) -> None:
        # Another server: what was found on the one before is forgotten
        # (its projects, its key), never brought back from this one.
        self.manifests, self.keys, self.looked_on = [], None, None
        self.choice.set_model(Gtk.StringList.new(['—']))
        self.choice.set_sensitive(False)
        self.button.set_sensitive(False)
        self.status.set_text('')
        destination = self._destination()
        encrypted = destination is not None and destination.encrypt
        self.pass_row.set_visible(encrypted)
        if encrypted:
            self.pass_row.set_text(lookup_passphrase(destination))

    def _look(self) -> None:
        destination = self._destination()
        if destination is None:
            return
        passphrase = self.pass_row.get_text()
        self.status.set_text(_('Connecting…'))

        def work() -> None:
            keys, found, error = None, [], ''
            try:
                keys = cloud.open_keys(destination, passphrase)
                found = cloud.list_projects(destination, keys)
            except CloudError as failure:
                error = str(failure)
            except Exception as failure:  # noqa: BLE001 - keep Carnet up
                error = f'{type(failure).__name__}: {failure}'
            GLib.idle_add(self._looked, keys, found, error, passphrase,
                          destination)

        threading.Thread(target=work, daemon=True).start()

    def _looked(self, keys, found: list[Manifest], error: str,
                passphrase: str, destination) -> bool:
        current = self._destination()
        if current is None or current.id != destination.id:
            return GLib.SOURCE_REMOVE   # another server chosen since
        if error:
            self.status.set_text(error)
            return GLib.SOURCE_REMOVE
        if destination.encrypt:
            store_passphrase(destination, passphrase)
        self.keys = keys
        self.manifests = found
        self.looked_on = destination
        labels = []
        for manifest in found:
            size = sum(int(e.get('size') or 0)
                       for e in manifest.files.values())
            labels.append(f'{manifest.title or manifest.project} — '
                          f'{GLib.format_size(size)}')
        self.choice.set_model(Gtk.StringList.new(labels or ['—']))
        self.choice.set_sensitive(bool(found))
        self.button.set_sensitive(bool(found))
        self.status.set_text(ngettext('%d project on this server',
                                      '%d projects on this server',
                                      len(found)) % len(found))
        return GLib.SOURCE_REMOVE

    def _on_project(self) -> None:
        """Offer the backups of the chosen project kept on the server."""
        index = self.choice.get_selected()
        versions = self.manifests[index].versions \
            if 0 <= index < len(self.manifests) else []
        labels = [_('The latest')]
        for version in versions:
            try:
                moment = GLib.DateTime.new_from_iso8601(version['at'], None)
                when = moment.to_local().format('%x %H:%M')
            except (TypeError, AttributeError):
                when = version['at']
            labels.append(_('Kept on %s') % when)
        self.version_row.set_model(Gtk.StringList.new(labels))
        self.version_row.set_selected(0)
        self.version_row.set_sensitive(bool(versions))

    def _choose(self) -> None:
        dialog = Gtk.FileDialog(title=_('Folder for the media'))

        def chosen(source, result) -> None:
            try:
                self.folder = Path(source.select_folder_finish(
                    result).get_path())
            except GLib.Error:
                return
            self.folder_row.set_subtitle(str(self.folder))

        dialog.select_folder(self.manager, None, chosen)

    def _restore(self) -> None:
        index = self.choice.get_selected()
        if not 0 <= index < len(self.manifests):
            return
        manifest = self.manifests[index]
        destination = self.looked_on
        if destination is None:
            return
        chosen = self.version_row.get_selected()
        version = manifest.versions[chosen - 1]['remote'] \
            if 0 < chosen <= len(manifest.versions) else ''
        keys = self.keys
        media_root, roots, place = None, {}, None
        if self.media_row.get_active():
            name = safe_filename(manifest.media_root or manifest.title
                                 or manifest.project)
            media_root = self.folder / name
            # Each kind into its folder of the Preferences, if it has one.
            roots = restore_roots(default_kind_roots(self.app.db),
                                  media_root)
            place = Placement(roots, [
                str(e.get('path') or '')[len('media/'):]
                for e in manifest.files.values()
                if str(e.get('path') or '').startswith('media/')])
        stop = threading.Event()
        cancellable = Gio.Cancellable()

        def halt() -> None:
            stop.set()
            cancellable.cancel()    # even a read that hangs

        task = self.app.activity.add(
            _('Bringing back %s') % (manifest.title or manifest.project),
            halt)
        total = sum(int(e.get('stored') or e.get('size') or 0)
                    for e in manifest.files.values())
        done = [0]
        near = self.app.db.path.parent if self.app.db.path else None
        work_dir = Path(tempfile.mkdtemp(prefix='.carnet-restore-',
                                         dir=near))
        backup = work_dir / 'project.zip'

        def moved(count: int) -> None:
            done[0] += count
            GLib.idle_add(task.update, done[0] / total if total else -1)

        def work() -> None:
            failed, error = [], ''
            try:
                failed = cloud.fetch_project(destination, keys, manifest,
                                             backup, place, stop, moved,
                                             cancellable, version)
            except CloudError as failure:
                error = str(failure)
            except Exception as failure:  # noqa: BLE001 - keep Carnet up
                error = f'{type(failure).__name__}: {failure}'
            GLib.idle_add(self._fetched, task, manifest, backup, media_root,
                          roots, failed, error, work_dir, version)

        threading.Thread(target=work, daemon=True).start()
        self.close()

    def _fetched(self, task, manifest: Manifest, backup: Path,
                 media_root: Path | None, roots: dict[str, Path],
                 failed: list[str], error: str,
                 work_dir: Path, version: str = '') -> bool:
        task.finish()
        db = self.app.db
        away = False
        try:
            if not error:
                away = manifest.project in db.hidden_projects()
                db.set_hidden(manifest.project, False)
                # An older version, or a project deleted since, comes
                # back as it was kept, here and on the other computers.
                bring_back(db, backup, overwrite=bool(version))
                if media_root is not None:
                    found = db.find_project_by_uuid(manifest.project)
                    set_restored_roots(db, manifest.project, restored_folder(
                        db, found.title if found else '', media_root,
                        roots), roots)
        except BackupError as failure:
            error = str(failure)
        except (sqlite3.Error, OSError) as failure:
            error = f'{type(failure).__name__}: {failure}'
        finally:
            backup.unlink(missing_ok=True)
            try:
                work_dir.rmdir()
            except OSError:
                pass
        if error:
            self.manager.toast(_('The project could not be brought back: '
                                 '%s') % error)
        else:
            if failed:
                self.manager.toast(ngettext(
                    '%d file could not be brought back',
                    '%d files could not be brought back',
                    len(failed)) % len(failed))
            self.on_done(manifest.project)
            if away:
                resume_sync(self.manager)
        return GLib.SOURCE_REMOVE


def restore(manager, on_done) -> None:
    RestoreDialog(manager, on_done).present(manager)
