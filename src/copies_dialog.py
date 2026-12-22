# copies_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Where the media of a project exist (see `copies`): this computer, the
external disk they are stored on (even unplugged), the Cloud's server, the backup disks; the missing ones copied onto a disk
plugged in."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Gtk

from . import copies, disks
from .media_page import home_relative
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
    """Each place and how many media it holds; the missing copied."""

    def __init__(self, window):
        super().__init__(title=_('Copies of the media'), content_width=560)
        self.window = window
        self.page = Adw.PreferencesPage()
        view = Adw.ToolbarView(content=self.page)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        self._groups: list[Adw.PreferencesGroup] = []
        self._stop: threading.Event | None = None
        self._shown: list = []
        self.show()
        # A disk plugged in or out while it is open (see `look`).
        window.dashboard.copies_dialog = self
        self.connect('closed', lambda _d: setattr(
            window.dashboard, 'copies_dialog', None))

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
        for disk in copies.load_disks(db):
            line = row(disk.name, found.by_place.get(disk.name, 0),
                       home_relative(Path(disk.path)) if disk.here else
                       _('Not plugged in: what it held last time'))
            have = copies.seen(db, disk, project)
            missing = [m for m in media
                       if m.path is not None and have.get(m.uuid) != m.size]
            if disk.here and missing:
                copy = Gtk.Button(
                    label=ngettext('Copy %d media', 'Copy %d media',
                                   len(missing)) % len(missing),
                    valign=Gtk.Align.CENTER,
                    css_classes=['suggested-action'])
                copy.connect('clicked', lambda _b, d=disk: self._copy(d))
                line.add_suffix(copy)
            forget = Gtk.Button(icon_name='user-trash-symbolic',
                                valign=Gtk.Align.CENTER,
                                tooltip_text=_('Not a backup disk any more '
                                               '(nothing is deleted on it)'),
                                css_classes=['flat'])
            forget.connect('clicked', lambda _b, d=disk: self._forget(d))
            line.add_suffix(forget)
        add = Adw.ButtonRow(title=_('Add a backup disk…'),
                            start_icon_name='list-add-symbolic')
        add.connect('activated', lambda _r: self._choose_disk())
        places.add(add)
        self._add(places)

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
            disks = copies.load_disks(db)
            if path and all(d.path != path for d in disks):
                disks.append(copies.new_disk(path))
                copies.save_disks(db, disks)
            self.show()

        dialog.select_folder(self.window, None, chosen)

    def _forget(self, disk: copies.Disk) -> None:
        db = self.window.db
        copies.save_disks(db, [d for d in copies.load_disks(db)
                               if d.id != disk.id])
        self.show()
        self.window.dashboard.show_copies()

    def _copy(self, disk: copies.Disk) -> None:
        """The missing media onto the disk, verified, in the background."""
        window = self.window
        db, project = window.db, window.project
        media = media_of(window)
        have = copies.seen(db, disk, project)
        app = window.get_application()
        stop = threading.Event()
        task = app.activity.add(_('Copying the media onto %s') % disk.name,
                                stop.set)

        def work() -> None:
            result, errors = copies.copy_missing(
                disk, project, media, have,
                lambda done, total: GLib.idle_add(task.update,
                                                  done / total), stop)
            GLib.idle_add(finished, result, errors)

        def finished(result: dict, errors: list[str]) -> bool:
            task.finish()
            copies.set_seen(db, disk, project, result)
            window.dashboard.show_copies()
            if errors:
                window.toast(ngettext('%d media could not be copied',
                                      '%d media could not be copied',
                                      len(errors)) % len(errors))
            else:
                window.toast(_('The media are on %s') % disk.name)
            if self.get_root() is not None:
                self.show()
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()
