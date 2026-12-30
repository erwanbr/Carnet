# cloud_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Cloud tab: where this project is copied, and how far it got.

The server and what is sent are settings of this computer (see
`cloud_service`); the servers themselves are set up in Preferences ›
Cloud.
"""

from __future__ import annotations

from datetime import datetime
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Gtk

from . import cloud_sync, disks
from .cloud_service import PHOTOS, Received
from .sync import device_id, list_devices
from .widgets import follow


def _files(count: int, size: int) -> str:
    return ngettext('%(count)d file · %(size)s', '%(count)d files · %(size)s',
                    count) % {'count': count,
                              'size': GLib.format_size(size)}


def _when(stamp: str) -> str:
    try:
        moment = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    except ValueError:
        return ''
    return moment.astimezone().strftime('%x %H:%M')


def _check_text(state: dict, sound: int) -> str:
    """What the daily check of the server found (each file there, at its
    size: its content is not read), and the last one if it failed."""
    lines = []
    checked = _when(state.get('verified_at') or '')
    found = state.get('verified') or {}
    if not isinstance(found, dict):
        found = {}
    bad = (found.get('missing') or 0) + (found.get('wrong') or 0)
    # Only what was sent is checked: what is left to send is not.
    # What was sent since was checked as it went (its size, there):
    # the count is the sent one now, not the one of that check.
    if checked:
        lines.append(
            ngettext('%(when)s: %(count)d file was missing from the server '
                     'or of the wrong size, sent again',
                     '%(when)s: %(count)d files were missing from the '
                     'server or of the wrong size, sent again', bad)
            % {'when': checked, 'count': bad} if bad else
            ngettext('%(when)s: the %(count)d file sent is on the server, '
                     'at the right size',
                     '%(when)s: the %(count)d files sent are on the '
                     'server, at the right size', sound)
            % {'when': checked, 'count': sound})
    failed = _when(state.get('verify_failed_at') or '')
    if failed:
        lines.append(_('%(when)s: the check failed, it will be tried '
                       'again (%(error)s)')
                     % {'when': failed,
                        'error': state.get('verify_error') or '?'})
    return '\n'.join(lines)


class CloudPage(Adw.Bin):
    """A project's copy on a server."""

    def __init__(self, window, **kwargs):
        super().__init__(**kwargs)
        self.window = window
        self._loading = False
        self._summary = None        # as last read, the files looked at
        page = Adw.PreferencesPage()
        page.add(self._settings_group())
        page.add(self._verdict_group())
        page.add(self._state_group())
        self.set_child(page)
        service = self.service
        if service is not None:
            follow(window, service, 'changed', self._on_changed)
            follow(window, service, 'copies-changed', self._sent_more)
            follow(window, service, 'placing-changed', self._on_received)
        self.connect('map', lambda _w: self.refresh())

    @property
    def service(self):
        return getattr(self.window.get_application(), 'cloud', None)

    @property
    def project(self):
        return self.window.project

    # -- settings ---------------------------------------------------------

    def _settings_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(
            title=_('Copy on a server'),
            description=_('So that the disk you carry is not the only copy: '
                          'the project’s data first, then the interviews, '
                          'the chosen photos (Export settings), the other '
                          'photos, the videos.'))
        self.server_row = Adw.ComboRow(title=_('Server'))
        group.add(self.server_row)
        self.none_row = Adw.ActionRow(
            title=_('No server yet'),
            subtitle=_('Add one in Preferences › Cloud'), activatable=True,
            action_name='app.preferences')
        self.none_row.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))
        group.add(self.none_row)
        self.auto_row = Adw.SwitchRow(
            title=_('Send automatically'),
            subtitle=_('After each import, and whenever the network '
                       'allows'))
        group.add(self.auto_row)
        self.photos_row = Adw.ComboRow(title=_('Photos'),
                                       model=Gtk.StringList.new([
                                           _('All'), _('Chosen only'),
                                           _('None')]))
        group.add(self.photos_row)
        self.videos_row = Adw.SwitchRow(title=_('Videos'),
                                        subtitle=_('The heaviest: last'))
        group.add(self.videos_row)
        for row, signal in ((self.server_row, 'notify::selected'),
                            (self.auto_row, 'notify::active'),
                            (self.photos_row, 'notify::selected'),
                            (self.videos_row, 'notify::active')):
            row.connect(signal, lambda *_a: self._save())
        return group

    def _save(self) -> None:
        if self._loading or self.service is None:
            return
        settings = self.service.settings(self.project)
        index = self.server_row.get_selected()
        settings.destination = (self._ids[index]
                                if 0 <= index < len(self._ids) else '')
        settings.auto = self.auto_row.get_active()
        settings.photos = PHOTOS[self.photos_row.get_selected()]
        settings.videos = self.videos_row.get_active()
        self.service.set_settings(self.project, settings)
        self._show_state()

    # -- state ------------------------------------------------------------

    def _verdict_group(self) -> Adw.PreferencesGroup:
        """At a glance: up to date (green), behind (orange), failing
        (red), sending (blue)."""
        group = Adw.PreferencesGroup(title=_('State'))
        self.verdict = Gtk.Label(xalign=0, wrap=True,
                                 css_classes=['title-4'])
        self.verdict_detail = Gtk.Label(xalign=0, wrap=True,
                                        css_classes=['dim-label'])
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.append(self.verdict)
        box.append(self.verdict_detail)
        group.add(box)
        return group

    def _state_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        self.local_row = Adw.ActionRow(title=_('On this computer'),
                                       css_classes=['property'])
        self.local_row.add_prefix(Gtk.Image(icon_name='computer-symbolic'))
        self.sent_row = Adw.ActionRow(title=_('On the server'),
                                      css_classes=['property'])
        self.sent_row.add_prefix(Gtk.Image(
            icon_name='network-server-symbolic'))
        self.level = Gtk.LevelBar(valign=Gtk.Align.CENTER,
                                  width_request=120)
        self.level.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_LOW)
        self.level.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_HIGH)
        self.level.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_FULL)
        self.percent = Gtk.Label(css_classes=['numeric', 'dim-label'],
                                 width_chars=5, xalign=1)
        self.sent_row.add_suffix(self.level)
        self.sent_row.add_suffix(self.percent)
        self.todo_row = Adw.ActionRow(title=_('Still to send'),
                                      css_classes=['property'])
        self.todo_row.add_prefix(Gtk.Image(icon_name='send-to-symbolic'))
        self.bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER,
                                   width_request=140, visible=False)
        self.todo_row.add_suffix(self.bar)
        self.last_row = Adw.ActionRow(title=_('Last sent'),
                                      css_classes=['property'])
        # Once a day, what the server holds is looked at (see cloud).
        self.verified_row = Adw.ActionRow(title=_('Last checked'),
                                          use_markup=False,
                                          css_classes=['property'])
        self.error_row = Adw.ActionRow(title=_('Problem'),
                                       css_classes=['property', 'error'],
                                       subtitle_selectable=True)
        self.failed_row = Adw.ExpanderRow(title=_('Not sent'))
        self._failed: list[Gtk.Widget] = []
        for row in (self.local_row, self.sent_row, self.todo_row,
                    self.last_row, self.verified_row,
                    self.error_row, self.failed_row):
            group.add(row)
        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER,
                          margin_top=18)
        self.send_button = Gtk.Button(label=_('Send now'),
                                      css_classes=['suggested-action',
                                                   'pill'])
        self.send_button.connect('clicked', lambda _b: self._send())
        self.stop_button = Gtk.Button(label=_('Stop'), css_classes=['pill'])
        self.stop_button.connect('clicked', lambda _b: self.service.stop())
        buttons.append(self.send_button)
        buttons.append(self.stop_button)
        group.add(buttons)
        return group

    def refresh(self) -> None:
        service = self.service
        if service is None:
            return
        self._loading = True
        settings = service.settings(self.project)
        mirror = service.received(self.project) is not None
        # This computer is no server for what it receives itself.
        destinations = [d for d in service.destinations()
                        if not mirror or d.id == settings.destination
                        or not service.is_here(d)]
        self._ids = [''] + [d.id for d in destinations]
        self.server_row.set_model(Gtk.StringList.new(
            [_('This computer (mirror)') if mirror else _('None')]
            + [d.name for d in destinations]))
        self.server_row.set_selected(
            self._ids.index(settings.destination)
            if settings.destination in self._ids else 0)
        self.server_row.set_visible(mirror or bool(destinations))
        self.none_row.set_visible(not mirror and not destinations)
        self.auto_row.set_active(settings.auto)
        self.photos_row.set_selected(PHOTOS.index(settings.photos))
        self.videos_row.set_active(settings.videos)
        self._loading = False
        self._show_state()

    def _on_changed(self, _service, uuid: str) -> None:
        if uuid != self.project.uuid or not self.get_mapped():
            return
        service = self.service
        if service.running == uuid and self.bar.get_visible():
            done, total = service.progress     # only the progress moved
            self.bar.set_fraction(done / total if total else 0)
            self.todo_row.set_subtitle(_('Sending: %(done)s of %(total)s')
                                       % {'done': GLib.format_size(done),
                                          'total': GLib.format_size(total)})
            return
        self._show_state()

    def _on_received(self, _service) -> None:
        if self.get_mapped():
            self.refresh()

    def _sent_more(self, _service, uuid: str) -> None:
        """Files arrived on the server (a sending goes on): counted
        without looking at those of this computer again."""
        service = self.service
        if uuid != self.project.uuid or service.running != uuid or \
                self._summary is None or not self.get_mapped():
            return      # once it is over, `changed` shows it all
        summary = service.followed(self.project, self._summary)
        self._show_sent(summary)
        self._show_verdict(True, True, summary, '', '')

    def _show_sent(self, summary) -> None:
        text = _files(summary.sent_files, summary.sent_bytes)
        older = len(summary.older)
        if older:
            text += '\n' + ngettext(
                '%d more in an earlier version, to be updated',
                '%d more in an earlier version, to be updated',
                older) % older
        self.sent_row.set_subtitle(text)
        self.level.set_value(summary.fraction)
        self.percent.set_label(f'{summary.fraction:.0%}')

    def _show_state(self) -> None:
        service = self.service
        project = self.project
        settings = service.settings(project)
        active = bool(settings.destination)
        running = service.running == project.uuid
        received = None if active or running else service.received(project)
        for row in (self.auto_row, self.photos_row, self.videos_row):
            row.set_sensitive(active)
            row.set_visible(received is None)
        for widget in (self.level, self.percent, self.todo_row):
            widget.set_visible(received is None)
        self.sent_row.set_title(_('On the server') if received is None
                                else _('Received'))
        self.last_row.set_title(_('Last sent') if received is None
                                else _('Last received'))
        state = service.state(project)
        self._summary = service.summary(project)
        summary = service.followed(project, self._summary)
        self.local_row.set_subtitle(_files(summary.local_files,
                                           summary.local_bytes))
        if received is not None:
            self._show_mirror(received)
            return
        self._show_sent(summary)
        todo, size = summary.todo_files, summary.todo_bytes
        waiting = service.why_waiting()
        if running:
            done, total = service.progress
            self.bar.set_visible(True)
            self.bar.set_fraction(done / total if total else 0)
            self.todo_row.set_subtitle(_('Sending: %(done)s of %(total)s')
                                       % {'done': GLib.format_size(done),
                                          'total': GLib.format_size(total)})
        else:
            self.bar.set_visible(False)
            text = _files(todo, size)
            if not waiting and summary.away:
                waiting = disks.plug_to_send(set(summary.away.values()))
            self.todo_row.set_subtitle(
                f'{text} — {waiting}' if waiting and todo else text)
        # Under way again: what the last sending said is no longer so.
        error = '' if running else state.get('error') or ''
        self._show_verdict(active, running, summary, error, waiting)
        self.last_row.set_subtitle(_when(state.get('at') or '')
                                   or _('Never'))
        checked = _check_text(
            state, summary.sent_files + len(summary.older))
        self.verified_row.set_visible(bool(checked))
        self.verified_row.set_subtitle(checked)
        self.error_row.set_visible(bool(error))
        self.error_row.set_subtitle(error)
        for child in self._failed:
            self.failed_row.remove(child)
        self._failed = []
        failed = state.get('failed') or {}
        self.failed_row.set_visible(bool(failed))
        self.failed_row.set_subtitle(ngettext('%d file', '%d files',
                                              len(failed)) % len(failed))
        names = {m.uuid: m.rel_path.rpartition('/')[2]
                 for m in self.window.db.media(project.id)}
        for key, why in list(failed.items())[:100]:
            row = Adw.ActionRow(
                title=names.get(key.split(':')[0], key), subtitle=why,
                use_markup=False)
            self.failed_row.add_row(row)
            self._failed.append(row)
        self.send_button.set_visible(not running)
        self.send_button.set_sensitive(active and summary.can_send)
        self.stop_button.set_visible(running)

    def _show_mirror(self, received: Received) -> None:
        """This computer is where another one sends the project: nothing
        to send from here, what came is told."""
        service, project = self.service, self.project
        self.sent_row.set_subtitle(_files(len(received.keys),
                                          received.bytes))
        self.last_row.set_subtitle(_when(received.at))
        for widget in (self.verified_row, self.error_row, self.failed_row,
                       self.send_button, self.stop_button):
            widget.set_visible(False)
        sender = self._sender()
        lines = [_('%s sends this project here') % sender if sender
                 else _('Another computer sends this project here')]
        absent = service.gone_files(project)
        coming = len(absent - received.keys)
        if coming:
            lines.append(ngettext('%d media not received yet',
                                  '%d media not received yet', coming)
                         % coming)
        own = len({m.uuid for m in self.window.db.media(project.id)}
                  - absent - received.keys)
        if own:
            lines.append(ngettext(
                '%d media of this computer is not sent anywhere',
                '%d media of this computer are not sent anywhere', own)
                % own)
        self._tell('success', _('This computer is the mirror'),
                   '\n'.join(lines))

    def _sender(self) -> str:
        """The name of the other computer, '' when there are several (or
        none known): the mirror does not say which one sends."""
        db = self.window.db
        sync = getattr(self.window.get_application(), 'sync', None)
        destination = sync.destination if sync is not None else None
        others = list_devices(cloud_sync.cache_dir(destination),
                              device_id(db)) if destination else []
        return others[0].name if len(others) == 1 else ''

    def _show_verdict(self, active: bool, running: bool, summary,
                      error: str, waiting: str) -> None:
        """One coloured sentence: is everything on the server?"""
        todo = summary.todo_files
        if not active:
            style, text = 'dim-label', _('Not copied to a server')
            detail = _('Choose a server above.')
        elif running:
            style, text = 'accent', _('Sending…')
            detail = _('%(files)s still to send') % {
                'files': _files(todo, summary.todo_bytes)}
        elif error:
            style, text = 'error', _('The copy is failing')
            detail = error
        elif summary.failed:
            style = 'error'
            text = ngettext('%d file could not be sent',
                            '%d files could not be sent',
                            summary.failed) % summary.failed
            detail = _('They will be tried again; see below why.')
        elif todo:
            style = 'warning'
            absent = todo - len(summary.older)
            # Changed here since they were sent: a copy is there.
            text = ngettext('%d file is not on the server yet',
                            '%d files are not on the server yet',
                            absent) % absent if absent else ngettext(
                '%d file on the server is to be updated',
                '%d files on the server are to be updated', todo) % todo
            detail = waiting or (
                _('They are sent automatically, or with “Send now”.')
                if self.auto_row.get_active()
                else _('Send them with “Send now”.'))
        else:
            style, text = 'success', _('Up to date: everything is on the '
                                       'server')
            detail = ''
        self._tell(style, text, detail)

    def _tell(self, style: str, text: str, detail: str) -> None:
        for name in ('dim-label', 'accent', 'error', 'warning', 'success'):
            self.verdict.remove_css_class(name)
        self.verdict.add_css_class(style)
        self.verdict.set_label(text)
        self.verdict_detail.set_label(detail)
        self.verdict_detail.set_visible(bool(detail))

    def _send(self) -> None:
        self.window.flush()
        self.service.run(self.project, force=True)
        self._show_state()
