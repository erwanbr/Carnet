# copies_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Storage & Cloud: where the media of a project exist (see `copies`).
Its server (see `cloud_page`), this computer, the external disk they are
stored on (even unplugged), the backup disks, which `backup_service`
fills by itself."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Gtk

from . import copies, disks
from .cloud_page import StateCard, View, show_moved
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


def alone_of(window, found: copies.Count) -> set[str]:
    """The media in one place only. On a mirror, those another computer
    sent are there too, unless it says it no longer has them."""
    page = getattr(window, 'cloud', None)
    came = page.view().came if page is not None else frozenset()
    return set(found.alone()) - came


@dataclass
class Note:
    """What the row of Actions says, the window closed: the worst first,
    and whether something is under way."""

    text: str = ''
    style: str = ''         # 'error', 'warning' or ''
    busy: bool = False


def note_of(window, alone: int) -> Note:
    """`alone`: the media in one place only. No media is looked at."""
    page = getattr(window, 'cloud', None)
    view = page.view() if page is not None else View()
    backup = getattr(window.get_application(), 'backup', None)
    uuid = window.project.uuid
    job = backup.job(uuid) if backup is not None else None
    busy = view.sending or view.receiving or job is not None
    if view.failing:
        return Note(view.failing, 'error', busy)
    failed = sum(len(backup.failed(disk.id, uuid))
                 for disk in copies.load_disks(window.db)) \
        if backup is not None else 0
    if failed:
        return Note(ngettext('%d media could not be copied',
                             '%d media could not be copied',
                             failed) % failed, 'error', busy)
    if alone:
        return Note(ngettext('%d media in one place only',
                             '%d media in one place only', alone) % alone,
                    'warning', busy)
    if view.waits:
        return Note(view.waits, 'warning', busy)
    if view.sending:
        return Note(_('Sending to %s…') % view.server if view.server
                    else _('Sending…'), '', True)
    if view.receiving:
        return Note(_('Receiving from %s…') % view.sender if view.sender
                    else _('Receiving from another computer…'), '', True)
    if job is not None:
        return Note(_('Copying to %s…') % job.disk.name, '', True)
    return Note()


def open_storage(window, server: bool = False) -> StorageDialog:
    """Storage & Cloud, on its server's page if asked."""
    window.dashboard.close_storage()    # one at a time: the page is lent
    dialog = StorageDialog(window)
    if server:
        dialog.show_server()
    dialog.present(window)
    return dialog


class StorageDialog(Adw.Dialog):
    """Storage & Cloud: is every media in two places, the project's
    server (its page opens from there), then each disk and how many media
    it holds; the copies under way."""

    def __init__(self, window):
        super().__init__(title=_('Storage & Cloud'), content_width=560,
                         content_height=620)
        self.window = window
        self.page = Adw.PreferencesPage()
        view = Adw.ToolbarView(content=self.page)
        view.add_top_bar(Adw.HeaderBar())
        self.nav = Adw.NavigationView()
        self.nav.add(Adw.NavigationPage(child=view, tag='storage',
                                        title=_('Storage & Cloud')))
        # The window's own page of the Cloud, lent while this is open.
        self.cloud = window.cloud
        self._server_view = Adw.ToolbarView(content=self.cloud)
        self._server_view.add_top_bar(Adw.HeaderBar())
        self._server_page = Adw.NavigationPage(
            child=self._server_view, tag='server', title=_('Cloud'))
        self.nav.add(self._server_page)
        self.set_child(self.nav)
        self.backup = getattr(window.get_application(), 'backup', None)
        self.card = StateCard()
        state = Adw.PreferencesGroup()
        state.add(self.card)
        self.page.add(state)
        self.page.add(self._cloud_group())
        self._disks: Adw.PreferencesGroup | None = None
        self._copying: dict[str, Adw.ActionRow] = {}    # by backup disk
        self._shown: list = []
        self._view = View()
        self._followed: list = []
        self.cloud.watch('storage')
        self.show()
        # A disk plugged in or out while it is open (see `look`).
        window.dashboard.copies_dialog = self
        self._follow(self.cloud, 'told', self._on_told)
        if self.backup is not None:
            self._follow(self.backup, 'changed', lambda *_a: self.show())
            self._follow(self.backup, 'progress',
                         lambda *_a: self._show_progress())
        # The window closed with this open: nothing says so to a dialog.
        self._follow(window, 'unrealize', lambda *_a: self.let_go())
        # Hidden with the window while Carnet is locked.
        self.connect('map', lambda _d: self._on_map())
        cloud = self.cloud          # it unmaps once closed
        self.connect('unmap', lambda _d: cloud.rest('storage'))
        self.connect('closed', lambda _d: self._on_closed())
        if self.backup is not None:
            self.backup.soon(window)

    def _follow(self, source, signal: str, handler) -> None:
        self._followed.append((source, source.connect(signal, handler)))

    def _on_map(self) -> None:
        if self._followed:
            self.cloud.watch('storage')

    def let_go(self) -> None:
        """Closed: nothing is followed any more, the Cloud's page goes
        back to the window."""
        if not self._followed:
            return
        for source, handler in self._followed:
            source.disconnect(handler)
        self._followed = []
        self.cloud.rest('storage')
        self._server_view.set_content(None)
        if self.window.dashboard.copies_dialog is self:
            self.window.dashboard.copies_dialog = None

    def _on_closed(self) -> None:
        """Its widgets call back to it: let go of, or Python would keep
        each dialog ever opened."""
        self.let_go()
        self.set_child(None)
        for name, value in list(vars(self).items()):
            if isinstance(value, Gtk.Widget) and value is not self.window:
                delattr(self, name)
        self._copying = {}

    def show_server(self) -> None:
        if self.nav.get_visible_page() is not self._server_page:
            self.nav.push(self._server_page)

    # -- the server -------------------------------------------------------

    def _cloud_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_('Cloud'))
        self.server_row = Adw.ActionRow(use_markup=False, subtitle_lines=0,
                                        activatable=True)
        self.server_row.connect('activated', lambda _r: self.show_server())
        self.server_icon = Gtk.Image()
        self.server_row.add_prefix(self.server_icon)
        self.server_alert = Gtk.Image(icon_name='dialog-warning-symbolic',
                                      css_classes=['warning'])
        self.server_bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER)
        self.server_bar.add_css_class('short')
        self.server_held = Gtk.Label(css_classes=['dim-label', 'numeric'])
        self.server_stop = Gtk.Button(icon_name='process-stop-symbolic',
                                      valign=Gtk.Align.CENTER,
                                      tooltip_text=_('Stop'),
                                      css_classes=['flat'])
        self.server_stop.connect('clicked',
                                 lambda _b: self.cloud.service.stop())
        self.server_send = Gtk.Button(label=_('Send now'),
                                      valign=Gtk.Align.CENTER)
        self.server_send.connect('clicked', lambda _b: self.cloud.send())
        for widget in (self.server_alert, self.server_bar, self.server_held,
                       self.server_stop, self.server_send,
                       Gtk.Image(icon_name='go-next-symbolic',
                                 css_classes=['dim-label'])):
            self.server_row.add_suffix(widget)
        group.add(self.server_row)
        self.add_server = Adw.ButtonRow(title=_('Add a server…'),
                                        start_icon_name='list-add-symbolic',
                                        action_name='app.preferences')
        group.add(self.add_server)
        return group

    def _show_server_row(self) -> None:
        """The server of the project, or the computer that sends it here
        (this one is among the disks); without any, how to have one."""
        view = self._view
        service = self.cloud.service
        some = service is not None and bool(service.destinations())
        here = view.mirror and not view.server
        self.server_row.set_visible(bool(view.server) or here or some
                                    or view.sending)
        self.add_server.set_visible(not self.server_row.get_visible())
        self._server_page.set_title(
            view.server or here and view.sender or _('Cloud'))
        media = {m.uuid for m in self._looked.media}
        if here:
            title = view.sender or _('Another computer')
            line = _('Sends its media here')
            self.server_held.set_label(self._held(len(media & view.came)))
        elif view.server or view.sending:
            title, line = view.server or _('Server'), view.line
            self.server_held.set_label(self._held(
                self._found.by_place.get(view.server, 0)))
        else:
            title, line = _('Not copied to a server'), ''
        self.server_row.set_title(title)
        self.server_row.set_subtitle(line)
        self.server_held.set_visible(bool(media) and (
            here or bool(view.server)))
        # What goes on hides what went wrong before: told again at its end.
        wrong = bool(view.failing) and not view.sending
        self.server_icon.set_from_icon_name(
            'dialog-error-symbolic' if wrong else
            'network-server-symbolic')
        self.server_icon.set_css_classes(['error'] if wrong else [])
        self.server_alert.set_visible(bool(view.check))
        self.server_alert.set_tooltip_text(view.check or None)
        self.server_stop.set_visible(view.sending)
        self.server_send.set_visible(
            wrong and self.cloud.send_button.get_visible())
        self.server_send.set_sensitive(self.cloud.send_button.get_sensitive())
        self._show_sending()

    def _show_sending(self) -> None:
        """The sending under way, in place."""
        view = self._view
        self.server_bar.set_visible(view.sending)
        if view.sending:
            self.server_row.set_subtitle(view.line)
            show_moved(self.server_bar, view.fraction or 0)

    def _on_told(self, _page, moved: bool) -> None:
        """The Cloud's page says something else (`moved`: only the
        progress did). No file is read here."""
        self._view = self.cloud.view()
        if moved:
            self._show_sending()
        else:
            self.sent_more()

    # -- the card ---------------------------------------------------------

    def _show_card(self) -> None:
        view, media = self._view, self._looked.media
        if view.mirror:             # as its own page says it
            page = self.cloud
            self.card.tell(page.style, page.icon.get_icon_name(),
                           page.verdict.get_label(),
                           page.verdict_detail.get_label(), view.fraction)
            return
        alone = set(self._found.alone())
        if not media:
            self.card.tell('dim-label', 'drive-harddisk-symbolic',
                           _('No media in this project yet'), '')
        elif not alone:
            self.card.tell('success', 'object-select-symbolic',
                           _('Every media is in two places at least'), '')
        else:
            self.card.tell('warning', 'dialog-warning-symbolic', ngettext(
                '%d media in one place only', '%d media in one place only',
                len(alone)) % len(alone), self._way_out(alone))

    def _way_out(self, alone: set[str]) -> str:
        """What comes for the media in one place only, or what to do."""
        media, view = self._looked.media, self._view
        away = {m.disk for m in media if m.away and m.uuid in alone}
        if away:
            names = disk_names(self.window.db, media)
            return _('Plug in “%s” to copy its media') \
                % '”, “'.join(names[root] for root in sorted(away))
        if view.sending and view.server:
            return _('On their way to %s') % view.server
        job = self.backup.job(self.window.project.uuid) \
            if self.backup is not None else None
        if job is not None:
            return _('On their way to %s') % job.disk.name
        if not view.server and not copies.load_disks(self.window.db):
            return _('Add a server or a backup disk')
        return ''

    # -- the disks --------------------------------------------------------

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
        self._found = self._looked.count(servers_of(self.window))
        self._show_server_row()
        self._show_card()

    def _held(self, held: int) -> str:
        return _('%(held)d of %(total)d') % {
            'held': held, 'total': len(self._looked.media)}

    def show(self) -> None:
        window = self.window
        db = window.db
        self._shown = self._state()
        self._looked = look_at(window, scan=True)
        self._view = self.cloud.view()
        self.sent_more()
        media, found = self._looked.media, self._found
        names = disk_names(db, media)
        away = {m.disk for m in media if m.away}
        if self._disks is not None:
            self.page.remove(self._disks)
        self._disks = places = Adw.PreferencesGroup(title=_('Disks'))

        def row(title: str, held: int, subtitle: str = '',
                icon: str = 'drive-harddisk-symbolic') -> None:
            line = Adw.ActionRow(use_markup=False, title=title,
                                 subtitle=subtitle)
            line.add_prefix(Gtk.Image(icon_name=icon))
            line.add_suffix(Gtk.Label(label=self._held(held),
                                      css_classes=['dim-label', 'numeric']))
            places.add(line)

        here = _('This computer')
        if found.by_place.get(here) or not names:
            row(here, found.by_place.get(here, 0), icon='computer-symbolic')
        # The disk of the collection: its media are still on it when it
        # is not plugged in.
        for root, name in names.items():
            row(name, found.by_disk.get(root, 0),
                _('Not plugged in: what it held last time')
                if root in away else home_relative(Path(root)))
        self._backups(places, found)
        self.page.add(places)

    def _backups(self, group: Adw.PreferencesGroup,
                 found: copies.Count) -> None:
        """The backup disks, and what goes on with each."""
        window = self.window
        db, project = window.db, window.project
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
                line.bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER)
                line.bar.add_css_class('short')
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
        add = Adw.ButtonRow(
            title=_('Add a backup disk…'),
            start_icon_name='list-add-symbolic',
            tooltip_text=_('Carnet copies the media of the open project '
                           'onto the backup disks by itself: after each '
                           'import, and when the disk is plugged in. Every '
                           'copy is verified.'))
        add.connect('activated', lambda _r: self._choose_disk())
        group.add(add)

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
            if self._followed:      # still open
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
