# copies_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Where the media of a project exist (see `copies`): this computer, the
external disk they are stored on (even unplugged), the Cloud's server,
the backup disks, which `backup_service` fills by itself."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Gtk

from . import copies, disks
from .media_panel import home_relative
from .xmp import sidecar_paths


def media_of(window) -> list[copies.Media]:
    """The project's media as the copies see them."""
    found = []
    known = disks.known_disks(window.db)
    for item in getattr(window.media, '_items', []):
        # Media knows which files are here (it looks in a thread).
        here = item.path if item.available and item.path is not None \
            else None
        found.append(copies.Media(
            item.media.uuid, item.media.rel_path, item.media.size, here,
            sidecar_paths(here) if here is not None else []))
        # Seen on a disk not there now: still on it.
        found[-1].away = here is None and item.linked and \
            item.absence.state in (disks.UNPLUGGED, disks.UNMOUNTED)
        if here is not None or found[-1].away:
            disk = disks.disk_at(known, item.path)
            found[-1].disk = disk.root if disk is not None else ''
    return found


def disk_names(db, media: list[copies.Media]) -> dict[str, str]:
    """The external disks the media are stored on: where -> name."""
    known = disks.known_disks(db)
    return {root: disks.disk_at(known, root + '/x').name
            for root in sorted({m.disk for m in media if m.disk})}


def servers_of(window) -> dict[str, set[str]]:
    """The server of the project's Cloud and the media it was sent."""
    app = window.get_application()
    service = getattr(app, 'cloud', None)
    if service is None:
        return {}
    settings = service.settings(window.project)
    destination = service.destination(settings.destination) \
        if settings.destination else None
    if destination is None:
        return {}
    return {destination.name: service.on_server(window.project)}


@dataclass
class Looked:
    """The media and the backup disks, as looked at: during a sending
    only what the server holds is counted anew, no file is read."""

    media: list[copies.Media]
    held: dict[str, dict[str, int]]     # by the backup disks
    roots: dict[str, str]

    def count(self, servers: dict[str, set[str]]) -> copies.Count:
        return copies.count(self.media, servers, self.held,
                            _('This computer'), self.roots)


def look_at(window, scan: bool = False) -> Looked:
    """`scan`: look again at the disks plugged in."""
    db, project = window.db, window.project
    media = media_of(window)
    held, roots = {}, {}
    known = disks.known_disks(db)
    for disk in copies.load_disks(db):
        at = disks.disk_at(known, disk.path)
        roots[disk.name] = at.root if at is not None else ''
        if scan and disk.here:
            copies.set_seen(db, disk, project,
                            copies.scan(disk, project, media))
        held[disk.name] = copies.seen(db, disk, project)
    return Looked(media, held, roots)


def count_of(window, scan: bool = False) -> copies.Count:
    """How many places hold each media; `scan`: see `look_at`."""
    return look_at(window, scan).count(servers_of(window))


class CopiesDialog(Adw.Dialog):
    """Each place and how many media it holds; the copies under way."""

    def __init__(self, window):
        super().__init__(title=_('Copies of the media'), content_width=560)
        self.window = window
        self.page = Adw.PreferencesPage()
        view = Adw.ToolbarView(content=self.page)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        self._groups: list[Adw.PreferencesGroup] = []
        self._copying: dict[str, Adw.ActionRow] = {}    # by backup disk
        self.backup = getattr(window.get_application(), 'backup', None)
        self._shown: list = []
        self.show()
        # A disk plugged in or out while it is open (see `look`).
        window.dashboard.copies_dialog = self
        followed = [] if self.backup is None else [
            self.backup.connect('changed', lambda *_a: self.show()),
            self.backup.connect('progress',
                                lambda *_a: self._show_progress())]

        def closed(_dialog) -> None:
            window.dashboard.copies_dialog = None
            while followed:
                self.backup.disconnect(followed.pop())
        self.connect('closed', closed)
        if self.backup is not None:
            self.backup.soon(window)

    def _state(self) -> list:
        """What the list depends on: where the media are, the disks."""
        return [[(m.uuid, m.path is not None, m.away, m.disk)
                 for m in media_of(self.window)],
                [(d.path, d.here) for d in copies.load_disks(self.window.db)]]

    def look(self) -> None:
        """The media were looked at again: shown anew if that changed."""
        if self._state() != self._shown:
            self.show()

    def sent_more(self) -> None:
        """The server holds other media (a sending goes on): only the
        numbers change, in place, from what was last looked at."""
        servers = servers_of(self.window)
        if list(servers) != list(self._servers):
            self.show()             # another server
            return
        found = self._looked.count(servers)
        for name, label in self._servers.items():
            label.set_label(self._held(found.by_place.get(name, 0)))
        self._summary.set_description(self._told(len(found.alone())))

    def _held(self, held: int) -> str:
        return _('%(held)d of %(total)d') % {
            'held': held, 'total': len(self._looked.media)}

    def _told(self, alone: int) -> str:
        """How many media are in one place only, and what to plug in."""
        if not alone:
            return _('Every media exists in two places at least.')
        text = ngettext('%d media exists in one place only.',
                        '%d media exist in one place only.', alone) % alone
        media = self._looked.media
        away = {m.disk for m in media if m.away}
        if away:
            names = disk_names(self.window.db, media)
            text += ' ' + _('Plug in “%s” to copy its media.') \
                % '”, “'.join(names[root] for root in sorted(away))
        return text

    def show(self) -> None:
        for group in self._groups:
            self.page.remove(group)
        self._groups = []
        self._shown = self._state()
        window = self.window
        db, project = window.db, window.project
        self._looked = look_at(window, scan=True)
        media = self._looked.media
        servers = servers_of(window)
        found = self._looked.count(servers)
        names = disk_names(db, media)
        away = {m.disk for m in media if m.away}
        self._summary = Adw.PreferencesGroup(
            description=self._told(len(found.alone())))
        self._add(self._summary)
        places = Adw.PreferencesGroup(title=_('Where they are'))

        def row(title: str, held: int, subtitle: str = '',
                icon: str = 'drive-harddisk-symbolic') -> Adw.ActionRow:
            line = Adw.ActionRow(title=title, subtitle=subtitle)
            line.add_prefix(Gtk.Image(icon_name=icon))
            line.held = Gtk.Label(label=self._held(held),
                                  css_classes=['dim-label', 'numeric'])
            line.add_suffix(line.held)
            places.add(line)
            return line

        here = _('This computer')
        if found.by_place.get(here) or not names:
            row(here, found.by_place.get(here, 0), icon='computer-symbolic')
        # The disk of the collection: its media are still on it when it
        # is not plugged in.
        for root, name in names.items():
            row(name, found.by_disk.get(root, 0),
                _('Not plugged in: what it held last time')
                if root in away else home_relative(Path(root)))
        self._servers = {
            name: row(name, found.by_place.get(name, 0),
                      _('Sent by the Cloud'), 'network-server-symbolic').held
            for name in servers}
        self._add(places)
        self._add(self._backups(found))

    def _backups(self, found: copies.Count) -> Adw.PreferencesGroup:
        """The backup disks, and what goes on with each."""
        window = self.window
        db, project = window.db, window.project
        group = Adw.PreferencesGroup(
            title=_('Backup disks'),
            description=_('Carnet copies the media of the open project onto '
                          'them by itself: after each import, and when the '
                          'disk is plugged in. Every copy is verified.'))
        known = disks.known_disks(db)
        self._copying = {}
        for disk in copies.load_disks(db):
            held = found.by_place.get(disk.name, 0)
            job = self.backup.job(project.uuid, disk.id) \
                if self.backup is not None else None
            line = Adw.ActionRow(use_markup=False, title=disk.name,
                                 subtitle_lines=3)
            line.add_prefix(Gtk.Image(icon_name='drive-harddisk-symbolic'))
            line.held = Gtk.Label(label=self._held(held),
                                  css_classes=['dim-label', 'numeric'])
            text, button = self._disk_state(disk, disks.disk_at(
                known, disk.path))
            if job is not None:
                line.bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER,
                                           width_request=90)
                line.add_suffix(line.bar)
                self._copying[disk.id] = line
            line.add_suffix(line.held)
            line.set_subtitle(text)
            if job is not None:
                stop = Gtk.Button(icon_name='process-stop-symbolic',
                                  valign=Gtk.Align.CENTER,
                                  tooltip_text=_('Stop'),
                                  css_classes=['flat'])
                stop.connect('clicked',
                             lambda _b, d=disk: self.backup.stop(d.id))
                line.add_suffix(stop)
            elif button and self.backup is not None:
                copy = Gtk.Button(label=button, valign=Gtk.Align.CENTER)
                copy.connect('clicked', lambda _b, d=disk:
                             self.backup.retry(d, self.window))
                line.add_suffix(copy)
            forget = Gtk.Button(icon_name='list-remove-symbolic',
                                valign=Gtk.Align.CENTER,
                                tooltip_text=_('Remove this backup disk'),
                                css_classes=['flat'])
            forget.connect('clicked', lambda _b, d=disk: self._forget(d))
            line.add_suffix(forget)
            group.add(line)
        self._show_progress()
        add = Adw.ButtonRow(title=_('Add a backup disk…'),
                            start_icon_name='list-add-symbolic')
        add.connect('activated', lambda _r: self._choose_disk())
        group.add(add)
        return group

    def _disk_state(self, disk: copies.Disk, at) -> tuple[str, str]:
        """What is said of a backup disk, and its button ('': none)."""
        db, project = self.window.db, self.window.project
        if not disk.here:
            return _('Not plugged in: what it held last time'), ''
        where = home_relative(Path(disk.path))
        media = self._looked.media
        apart = copies.elsewhere(media, at)
        if media and not apart:
            return _('The media are on this very disk: choose another '
                     'one for their copies'), ''
        left = len(copies.missing(apart, copies.seen(db, disk, project)))
        failed = self.backup.failed(disk.id, project.uuid) \
            if self.backup is not None else {}
        if failed and left:
            return ngettext('%d media could not be copied',
                            '%d media could not be copied',
                            len(failed)) % len(failed) + '\n' + \
                next(iter(failed.values())), _('Try again')
        if left:
            text = ngettext('%d media to copy', '%d media to copy',
                            left) % left
            if self.backup is not None and self.backup.stopped(disk.id):
                text = _('Stopped: %s') % text
            return f'{text}\n{where}', _('Copy now')
        return _('Up to date') + f'\n{where}', ''

    def _show_progress(self) -> None:
        """The copy under way, in place."""
        for disk_id, line in self._copying.items():
            job = self.backup.job(self.window.project.uuid, disk_id)
            if job is None:
                continue
            line.set_subtitle(_('Copying: %s') % self.backup.count_text(job))
            line.bar.set_fraction(job.fraction)
            line.held.set_label(self._held(job.held + job.copied))

    def _add(self, group: Adw.PreferencesGroup) -> None:
        self.page.add(group)
        self._groups.append(group)

    def _choose_disk(self) -> None:
        dialog = Gtk.FileDialog(title=_('Backup disk'))

        def chosen(source, result) -> None:
            try:
                path = source.select_folder_finish(result).get_path()
            except GLib.Error:
                return
            db = self.window.db
            declared = copies.load_disks(db)
            if path and all(d.path != path for d in declared):
                disk = copies.new_disk(path)
                copies.save_disks(db, [*declared, disk])
                # Told, once unplugged, from the folder it leaves.
                disks.remember(db, [path])
            if self.backup is not None:
                self.backup.soon(self.window)
            self.show()

        dialog.select_folder(self.window, None, chosen)

    def _forget(self, disk: copies.Disk) -> None:
        db = self.window.db
        if self.backup is not None:
            self.backup.stop(disk.id)
        copies.save_disks(db, [d for d in copies.load_disks(db)
                               if d.id != disk.id])
        self.show()
        self.window.dashboard.show_copies()
