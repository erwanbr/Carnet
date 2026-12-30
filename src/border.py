# border.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Border mode in the interface: putting a project away, bringing it back.

See `vault` for the encrypted file itself. Putting away removes the
project from this computer only: the other computers keep theirs, and
synchronisation leaves it alone until it is brought back.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from datetime import datetime
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path
from uuid import uuid4

from gi.repository import Adw, GLib, Gtk

from .backup import BackupError, export_backup, import_backup
from .db import Database
from .guards import restorable_folder, valid_id
from .media import (Placement, default_kind_roots, restore_roots,
                    restored_folder, set_restored_roots)
from .sync_service import forget_cache, sync_destination
from .thumbnails import thumbnail_file
from .widgets import MoreRow
from .vault import (MINIMUM_PASSPHRASE, SUFFIX, VaultContent, VaultError,
                    open_vault, project_files, temporary_dir,
                    write_vault)


class Working(Adw.Dialog):
    """A progress bar while a vault is written or opened."""

    def __init__(self, title: str, total: int):
        super().__init__(title=title, content_width=420, can_close=False)
        self.total = max(1, total)
        self.done = 0
        self.bar = Gtk.ProgressBar(show_text=True)
        self.label = Gtk.Label(wrap=True, css_classes=['dim-label'],
                               label=_('Encrypting, then checking every '
                                       'byte…'))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=24, margin_bottom=24, margin_start=24,
                      margin_end=24)
        box.append(Adw.Spinner(height_request=32))
        box.append(self.bar)
        box.append(self.label)
        self.set_child(box)

    def advance(self, size: int) -> None:
        """From a worker thread."""
        self.done += size
        GLib.idle_add(self._show)

    def _show(self) -> bool:
        fraction = min(1.0, self.done / self.total)
        self.bar.set_fraction(fraction)
        self.bar.set_text(f'{round(100 * fraction)} %')
        return GLib.SOURCE_REMOVE

    def finish(self) -> None:
        self.set_can_close(True)
        self.close()


class BorderDialog(Adw.Dialog):
    """Put the project of a window away, in an encrypted vault."""

    def __init__(self, window):
        super().__init__(title=_('Border mode'), content_width=480)
        self.window = window
        db, project = window.db, window.project
        self._files = project_files(db, project)
        size = sum(path.stat().st_size for path, _name in self._files)
        self._folder = str(Path.home())

        header = Adw.HeaderBar(show_start_title_buttons=False,
                               show_end_title_buttons=False)
        cancel = Gtk.Button(label=_('Cancel'))
        cancel.connect('clicked', lambda _b: self.close())
        self.go = Gtk.Button(label=_('Put away'), sensitive=False,
                             css_classes=['destructive-action'])
        self.go.connect('clicked', lambda _b: self._start())
        header.pack_start(cancel)
        header.pack_end(self.go)

        page = Adw.PreferencesPage()
        secret = Adw.PreferencesGroup(description=_(
            '“%s” goes into one encrypted file, then leaves this computer. '
            'Only this passphrase brings it back.')
            % project.title)
        self.first = Adw.PasswordEntryRow(
            title=_('Passphrase (%d characters or more)')
            % MINIMUM_PASSPHRASE)
        self.again = Adw.PasswordEntryRow(title=_('Passphrase again'))
        for row in (self.first, self.again):
            row.connect('changed', lambda _r: self._validate())
            secret.add(row)
        page.add(secret)

        what = Adw.PreferencesGroup()
        self.media_row = Adw.SwitchRow(
            title=_('The photos and videos too'),
            subtitle=ngettext(
                '%(count)d file, %(size)s', '%(count)d files, %(size)s',
                len(self._files)) % {
                'count': len(self._files), 'size': GLib.format_size(size)}
            if self._files else _('None of them is on this computer'),
            active=bool(self._files), sensitive=bool(self._files))
        what.add(self.media_row)
        self.place_row = Adw.ActionRow(
            title=_('Saved in'), subtitle=self._folder,
            activatable=True, use_markup=False)
        self.place_row.add_suffix(Gtk.Image(icon_name='folder-open-symbolic'))
        self.place_row.connect('activated', lambda _r: self._choose_place())
        what.add(self.place_row)
        self.decoy_more = MoreRow(_('Decoy'), _('None'))
        self.decoy_more.connect('activated', lambda _r: self.pages.push(
            self.decoy_page))
        what.add(self.decoy_more)
        page.add(what)

        known = [_('Your other computers keep this project.')]
        if sync_destination(db) is not None:
            known.append(_('Synchronisation is paused here until it is '
                           'brought back.'))
        known.append(_('Erased files can sometimes be recovered: encrypt '
                       'the disk too.'))
        group = Adw.PreferencesGroup()
        group.add(Gtk.Label(label=' '.join(known), wrap=True, xalign=0,
                            css_classes=['caption', 'dim-label']))
        page.add(group)

        view = Adw.ToolbarView(content=page)
        view.add_top_bar(header)
        self.pages = Adw.NavigationView()
        self.pages.add(Adw.NavigationPage(title=_('Border mode'),
                                          child=view))
        self.decoy_page = self._build_decoy()
        self.set_child(self.pages)
        self.set_focus(self.first)
        self._validate()

    def _build_decoy(self) -> Adw.NavigationPage:
        """Under pressure, another passphrase opens a harmless project."""
        db, project = self.window.db, self.window.project
        self._decoys = [p for p in db.list_projects() if p.id != project.id]
        decoy = Adw.PreferencesGroup(description=_(
            'If someone forces you to open the vault, give this other '
            'passphrase: it opens a harmless project instead, without its '
            'media. Nothing shows that a vault has a decoy.'))
        self.decoy_row = Adw.ComboRow(
            title=_('Project it opens'),
            subtitle='' if self._decoys
            else _('There is no other project to show'),
            model=Gtk.StringList.new(
                [_('None')] + [p.title for p in self._decoys]),
            sensitive=bool(self._decoys))
        self.decoy_first = Adw.PasswordEntryRow(title=_('Decoy passphrase'))
        self.decoy_again = Adw.PasswordEntryRow(
            title=_('Decoy passphrase again'))
        self.decoy_row.connect('notify::selected',
                               lambda *_a: self._validate())
        decoy.add(self.decoy_row)
        for row in (self.decoy_first, self.decoy_again):
            row.connect('changed', lambda _r: self._validate())
            decoy.add(row)
        self.decoy_status = Gtk.Label(wrap=True, xalign=0, margin_top=6,
                                      css_classes=['caption', 'error'])
        decoy.add(self.decoy_status)
        page = Adw.PreferencesPage()
        page.add(decoy)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar(show_end_title_buttons=False))
        return Adw.NavigationPage(title=_('Decoy'), child=view)

    def _decoy(self):
        index = self.decoy_row.get_selected()
        return self._decoys[index - 1] if index > 0 else None

    def _validate(self) -> None:
        first = self.first.get_text()
        ok = len(first) >= MINIMUM_PASSPHRASE and \
            first == self.again.get_text()
        decoy = self._decoy() is not None
        for row in (self.decoy_first, self.decoy_again):
            row.set_sensitive(decoy)
        problem = ''
        if decoy:
            other = self.decoy_first.get_text()
            if len(other) < MINIMUM_PASSPHRASE:
                problem = _('The decoy passphrase needs at least %d '
                            'characters.') % MINIMUM_PASSPHRASE
            elif other != self.decoy_again.get_text():
                problem = _('The two decoy passphrases differ.')
            elif other == first:
                problem = _('The decoy passphrase must differ from the '
                            'real one.')
        self.decoy_status.set_text(problem)
        self.decoy_status.set_visible(bool(problem) and bool(
            self.decoy_first.get_text()))
        self.go.set_sensitive(ok and not problem)
        # Seen from the first page too: why it cannot be put away yet.
        self.decoy_more.set_value(self._decoy().title if decoy
                                  else _('None'))
        self.decoy_more.set_subtitle(problem)
        self.decoy_more.warning.set_visible(bool(problem))

    def _choose_place(self) -> None:
        dialog = Gtk.FileDialog(title=_('Vault saved in'))
        dialog.select_folder(self.window, None, self._on_place)

    def _on_place(self, dialog, result) -> None:
        try:
            self._folder = dialog.select_folder_finish(result).get_path()
        except GLib.Error:
            return
        self.place_row.set_subtitle(self._folder)

    def _start(self) -> None:
        window, db = self.window, self.window.db
        project = window.project
        passphrase = self.first.get_text()
        files = self._files if self.media_row.get_active() else []
        # The name says nothing of the project.
        name = f'carnet-{datetime.now():%Y%m%d}-{uuid4().hex[:6]}{SUFFIX}'
        target = Path(self._folder) / name
        # Where they come back: the project's media folder, and the
        # folder of each kind that had one.
        root = db.media_root(project.uuid) or next(
            (r for r in db.kind_roots(project.uuid).values() if r), '')
        own = db.own_kind_roots(project.uuid)   # a photo library…
        decoy = self._decoy()
        decoy_words = self.decoy_first.get_text() if decoy else ''
        decoy_places = (db.media_root(decoy.uuid),
                        db.own_kind_roots(decoy.uuid)) if decoy else None
        self.close()
        window.get_application().flush_windows()
        writer = getattr(window.get_application(), 'writer', None)
        if writer is not None:
            writer.flush()      # the XMP files put away as described
        # What the vault holds: the project as it is now.
        self._taken = db.get_project(project.id).updated_at
        total = 2 * sum(p.stat().st_size for p, _n in files) + 1
        working = Working(_('Putting the project away'), total)
        working.present(window)
        path = db.path

        def work() -> None:
            error = ''
            try:
                thread_db = Database(path)
                with temporary_dir(path.parent) as folder:
                    backup = Path(folder) / 'project.zip'
                    export_backup(thread_db, backup, [project.id])
                    harmless = None
                    if decoy is not None:     # its data, never its media
                        other = Path(folder) / 'decoy.zip'
                        export_backup(thread_db, other, [decoy.id])
                        harmless = (decoy_words, VaultContent(
                            decoy.uuid, other, decoy_places[0], [],
                            decoy_places[1]))
                    thread_db.close()
                    write_vault(target, passphrase, VaultContent(
                        project.uuid, backup, root, files, own),
                        working.advance, harmless)
            except (VaultError, BackupError, OSError) as failure:
                error = str(failure)
            GLib.idle_add(self._done, working, target, files, error)

        threading.Thread(target=work, daemon=True).start()

    def _done(self, working: Working, target: Path, files: list,
              error: str) -> bool:
        working.finish()
        window = self.window
        if error:
            print(f'carnet: border mode: {error}', file=sys.stderr)
            window.toast(_('The vault could not be made; nothing was '
                           'removed: %s') % error)
            return GLib.SOURCE_REMOVE
        now = window.db.get_project(window.project.id)
        if now is None or now.updated_at != self._taken:
            # A transcript ended, a synchronisation arrived…: the vault
            # lacks it, so nothing is removed.
            target.unlink(missing_ok=True)
            window.toast(_('The project changed while its vault was being '
                           'made; nothing was removed. Put it away again.'))
            return GLib.SOURCE_REMOVE
        put_away(window.get_application(), window.project, files)
        app = window.get_application()
        manager = app.show_manager()
        manager.toast(_('Project put away in %s. Keep the file and its '
                        'passphrase safe.') % target.name)
        if sync_destination(app.db) is not None:
            manager.toast(_('Automatic synchronisation is paused until the '
                            'project is brought back'))
        return GLib.SOURCE_REMOVE


def put_away(app, project, files: list[tuple[Path, str]]) -> None:
    """Remove a project from this computer only (its vault is checked),
    with the copy of the others' synchronised data, which holds it too."""
    db = app.db
    media = db.media(project.id)
    db.set_hidden(project.uuid, True)
    db.forget_media_places(project.uuid, [m.uuid for m in media])
    for item in media:
        thumb = thumbnail_file(db.thumbnails_dir, item.uuid)
        if thumb is not None:
            thumb.unlink(missing_ok=True)
    db.delete_project(project.id, remember=False)
    db.remove_cover(project.cover_path)
    if sync_destination(db) is not None:
        app.sync.pause()
        forget_cache(db)
    if app.calendar is not None:
        app.calendar.changed()      # its agenda leaves GNOME's calendar
    for path, _name in files:
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            print(f'carnet: cannot remove {path}: {error}', file=sys.stderr)


class OpenVaultDialog(Adw.Dialog):
    """Bring a project back from its vault."""

    def __init__(self, manager, source: Path,
                 on_done: Callable[[str], None]):
        super().__init__(title=_('Open a border vault'), content_width=460)
        self.manager = manager
        self.source = source
        self._on_done = on_done
        header = Adw.HeaderBar(show_start_title_buttons=False,
                               show_end_title_buttons=False)
        cancel = Gtk.Button(label=_('Cancel'))
        cancel.connect('clicked', lambda _b: self.close())
        self.go = Gtk.Button(label=_('Open'), css_classes=['suggested-action'],
                             sensitive=False)
        self.go.connect('clicked', lambda _b: self._start())
        header.pack_start(cancel)
        header.pack_end(self.go)
        self.passphrase = Adw.PasswordEntryRow(title=_('Passphrase'))
        self.passphrase.connect('changed', lambda r: self.go.set_sensitive(
            bool(r.get_text())))
        self.passphrase.connect('entry-activated', lambda _r: self._start())
        group = Adw.PreferencesGroup(description=source.name)
        group.add(self.passphrase)
        box = Gtk.Box(margin_top=12, margin_bottom=24, margin_start=24,
                      margin_end=24, orientation=Gtk.Orientation.VERTICAL)
        box.append(group)
        toolbar = Adw.ToolbarView(content=box)
        toolbar.add_top_bar(header)
        self.set_child(toolbar)
        self.set_focus(self.passphrase)

    def _start(self) -> None:
        if not self.passphrase.get_text():
            return
        passphrase = self.passphrase.get_text()
        self.close()
        app = self.manager.get_application()
        working = Working(_('Bringing the project back'),
                          self.source.stat().st_size)
        working.present(self.manager)
        db_path = app.db.path
        restored = Path.home() / f'Carnet-{datetime.now():%Y%m%d-%H%M%S}'

        defaults = default_kind_roots(app.db)

        # The vault names where its media go: only the person's own
        # folders or a disk (a forged vault could name ~/.config…).
        trusted = [*defaults.values(),
                   app.db.get_setting('default_media_base')]

        def media_folder(manifest: dict) -> Path:
            root = manifest.get('media_root') or ''
            if restorable_folder(root, trusted) and (
                    Path(root).is_dir() or Path(root).parent.is_dir()):
                return Path(root)
            return restored

        def media_roots(manifest: dict) -> dict[str, Path]:
            own = manifest.get('kind_roots')
            own = {kind: folder for kind, folder in own.items()
                   if isinstance(kind, str)
                   and restorable_folder(folder, trusted)
                   } if isinstance(own, dict) else {}
            return restore_roots(defaults, media_folder(manifest), own)

        def media_target(manifest: dict) -> Placement:
            return Placement(media_roots(manifest), manifest['files'])

        def work() -> None:
            error, manifest = '', None
            try:
                with temporary_dir(db_path.parent) as folder:
                    backup = Path(folder) / 'project.zip'
                    manifest = open_vault(self.source, passphrase, backup,
                                          media_target, working.advance)
                    GLib.idle_add(self._import, working, backup, manifest,
                                  media_folder(manifest),
                                  media_roots(manifest))
                    self._imported.wait()
            except Exception as failure:  # noqa: BLE001 - never stuck
                error = str(failure) or type(failure).__name__
                GLib.idle_add(self._failed, working, error)

        self._imported = threading.Event()
        threading.Thread(target=work, daemon=True).start()

    def _import(self, working: Working, backup: Path, manifest: dict,
                media_root: Path, roots: dict[str, Path]) -> bool:
        db = self.manager.db
        try:
            uuid = manifest.get('project') \
                if isinstance(manifest, dict) else None
            if not valid_id(uuid):
                raise BackupError('not a Carnet vault (no project)')
            # A project put away comes back whole; one still here (the
            # decoy, opened under pressure) is only shown, as it is.
            # Only a project put away is replaced whole; the archive
            # must be the very project its manifest names.
            hidden = uuid in db.hidden_projects()
            away = hidden or db.find_project_by_uuid(uuid) is None
            import_backup(db, backup, overwrite=hidden, expect=uuid)
            if hidden:
                db.set_hidden(uuid, False)
            if away:
                found = db.find_project_by_uuid(uuid)
                set_restored_roots(db, uuid, restored_folder(
                    db, found.title if found else '', media_root, roots),
                    roots)
        except Exception as error:  # noqa: BLE001 - never stuck
            self._failed(working, str(error) or type(error).__name__)
            return GLib.SOURCE_REMOVE
        finally:
            self._imported.set()
        working.finish()
        self._on_done(uuid)
        if hidden:
            resume_sync(self.manager)
        return GLib.SOURCE_REMOVE

    def _failed(self, working: Working, error: str) -> bool:
        working.finish()
        print(f'carnet: vault: {error}', file=sys.stderr)
        self.manager.toast(_('The vault could not be opened: %s') % error)
        return GLib.SOURCE_REMOVE


def resume_sync(manager) -> None:
    """A project put away is back: the synchronisation paused with it
    starts again. Never called for a decoy, opened under pressure:
    nothing must come from the other computers then, nor be told."""
    if manager.get_application().sync.resume():
        manager.toast(_('Your computers are synchronised again'))


def choose_vault(manager, on_done: Callable[[str], None]) -> None:
    vaults = Gtk.FileFilter(name=_('Border vaults'))
    vaults.add_pattern(f'*{SUFFIX}')
    dialog = Gtk.FileDialog(title=_('Open a border vault'),
                            default_filter=vaults)

    def chosen(source, result) -> None:
        try:
            path = Path(source.open_finish(result).get_path())
        except GLib.Error:
            return
        OpenVaultDialog(manager, path, on_done).present(manager)

    dialog.open(manager, None, chosen)
