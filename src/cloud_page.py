# cloud_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Cloud tab: where this project is copied, and how far it got.

What there is to know first, in one sentence and its button; then the
figures, what could not be sent, and the settings.

The server and what is sent are settings of this computer (see
`cloud_service`); the servers themselves are set up in Preferences ›
Cloud.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

from . import cloud_sync, disks
from .cloud import PRIORITY, local_media_folder
from .cloud_service import NO_FOLDER, NOT_KNOWN, PHOTOS, Received
from .dates import upper_first
from .sync import device_id, list_devices
from .widgets import follow


RECEIVING_SECONDS = 10 * 60     # without anything new: no longer coming
LOOK_SECONDS = 60               # what comes to a mirror, looked at again
STYLES = ('dim-label', 'accent', 'error', 'warning', 'success')


def _files(count: int, size: int) -> str:
    return ngettext('%(count)d file · %(size)s', '%(count)d files · %(size)s',
                    count) % {'count': count,
                              'size': GLib.format_size(size)}


def _files_of(summary) -> str:
    """How much of a project is on its server."""
    if not summary.todo_files:
        return _files(summary.sent_files, summary.sent_bytes)
    sent, total = map(GLib.format_size,
                      (summary.sent_bytes, summary.local_bytes))
    number, space, unit = sent.rpartition('\xa0')
    if space and total.endswith(space + unit):
        sent = number               # "1.8 of 2.9 GB"
    return ngettext(
        '%(sent)d of %(count)d file · %(size)s of %(total)s',
        '%(sent)d of %(count)d files · %(size)s of %(total)s',
        summary.local_files) % {
            'sent': summary.sent_files, 'count': summary.local_files,
            'size': sent, 'total': total}


def _when(stamp: str) -> str:
    try:
        moment = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    except ValueError:
        return ''
    return moment.astimezone().strftime('%x %H:%M')


def _check_found(state: dict) -> int:
    """How many files the last check found missing or wrong."""
    found = state.get('verified')
    return (found.get('missing') or 0) + (found.get('wrong') or 0) \
        if isinstance(found, dict) else 0


def _check_alarms(state: dict) -> bool:
    return bool(_check_found(state) or state.get('verify_failed_at'))


def _check_text(state: dict) -> str:
    """What the daily check of the server found (each file sent there, at
    its size: its content is not read), and the last one if it failed."""
    lines = []
    checked = _when(state.get('verified_at') or '')
    bad = _check_found(state)
    if checked:
        lines.append(
            ngettext('Checked %(when)s: %(count)d file was missing or of '
                     'the wrong size, sent again',
                     'Checked %(when)s: %(count)d files were missing or of '
                     'the wrong size, sent again', bad)
            % {'when': checked, 'count': bad} if bad else
            _('Checked %s: all that was sent is there, at the right size')
            % checked)
    failed = _when(state.get('verify_failed_at') or '')
    if failed:
        lines.append(_('The check of %(when)s failed, it will be tried '
                       'again (%(error)s)')
                     % {'when': failed,
                        'error': state.get('verify_error') or '?'})
    return '\n'.join(lines)


def _order_text() -> str:
    """What is sent first, and last."""
    names = {'project': _('the project’s data'), 'audio': _('sounds'),
             'chosen': _('chosen photos (Export settings)'),
             'sidecar': _('XMP files'), 'photo': _('other photos'),
             'video': _('videos')}
    return upper_first(', '.join(names[kind] for kind in sorted(
        PRIORITY, key=PRIORITY.get) if kind in names))


class CloudPage(Adw.Bin):
    """A project's copy on a server."""

    def __init__(self, window, **kwargs):
        super().__init__(**kwargs)
        self.window = window
        self._loading = False
        self._summary = None        # as last read, the files looked at
        self._mirror = False        # shown as such
        self._left = 0              # files of the sending under way
        page = Adw.PreferencesPage()
        page.add(self._state_group())
        page.add(self._figures_group())
        page.add(self._settings_group())
        self.set_child(page)
        service = self.service
        if service is not None:
            follow(window, service, 'changed', self._on_changed)
            follow(window, service, 'copies-changed', self._sent_more)
            follow(window, service, 'placing-changed', self._on_received)
        self._timer = 0             # while a mirror's page is shown
        self.connect('map', lambda _w: self._on_map())
        self.connect('unmap', lambda _w: self._stop_looking())

    @property
    def service(self):
        return getattr(self.window.get_application(), 'cloud', None)

    @property
    def project(self):
        return self.window.project

    def _on_map(self) -> None:
        self.refresh()
        if not self._timer:
            self._timer = GLib.timeout_add_seconds(LOOK_SECONDS, self._look)

    def _look(self) -> bool:
        """On a mirror nothing tells when files stop coming."""
        if self._mirror:
            self._show_state()
        return GLib.SOURCE_CONTINUE

    def _stop_looking(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0

    # -- what is shown ----------------------------------------------------

    def _state_group(self) -> Adw.PreferencesGroup:
        """At a glance: up to date (green), behind (orange), failing
        (red), sending (blue); and what to do about it."""
        self.icon = Gtk.Image(pixel_size=28, valign=Gtk.Align.CENTER)
        self.verdict = Gtk.Label(xalign=0, wrap=True,
                                 css_classes=['title-4'])
        self.verdict_detail = Gtk.Label(xalign=0, wrap=True,
                                        css_classes=['dim-label'])
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                        hexpand=True, valign=Gtk.Align.CENTER)
        texts.append(self.verdict)
        texts.append(self.verdict_detail)
        self.send_button = Gtk.Button(label=_('Send now'),
                                      valign=Gtk.Align.CENTER,
                                      css_classes=['suggested-action'])
        self.send_button.connect('clicked', lambda _b: self._send())
        self.stop_button = Gtk.Button(label=_('Stop'),
                                      valign=Gtk.Align.CENTER)
        self.stop_button.connect('clicked', lambda _b: self.service.stop())
        self.add_button = Gtk.Button(label=_('Add a server…'),
                                     valign=Gtk.Align.CENTER,
                                     action_name='app.preferences',
                                     css_classes=['suggested-action'])
        line = Gtk.Box(spacing=14)
        for widget in (self.icon, texts, self.send_button,
                       self.stop_button, self.add_button):
            line.append(widget)
        self.bar = Gtk.ProgressBar(visible=False)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                       margin_top=14, margin_bottom=14, margin_start=14,
                       margin_end=14)
        card.append(line)
        card.append(self.bar)
        group = Adw.PreferencesGroup()
        group.add(Adw.PreferencesRow(child=card, activatable=False,
                                     focusable=False))
        return group

    def _figures_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        self.sent_row = Adw.ActionRow(use_markup=False, subtitle_lines=0,
                                      css_classes=['property'])
        self.level = Gtk.LevelBar(valign=Gtk.Align.CENTER,
                                  width_request=120)
        self.level.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_LOW)
        self.level.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_HIGH)
        self.level.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_FULL)
        self.percent = Gtk.Label(css_classes=['numeric', 'dim-label'],
                                 width_chars=5, xalign=1)
        self.alert = Gtk.Image(icon_name='dialog-warning-symbolic',
                               css_classes=['warning'], visible=False)
        self.sent_row.add_suffix(self.alert)
        self.sent_row.add_suffix(self.level)
        self.sent_row.add_suffix(self.percent)
        group.add(self.sent_row)
        self.failed_row = Adw.ExpanderRow(title=_('Not sent'))
        self._failed: list[Gtk.Widget] = []
        group.add(self.failed_row)
        return group

    # -- settings ---------------------------------------------------------

    def _settings_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        self.server_row = Adw.ComboRow(title=_('Server'))
        self.server_row.connect('notify::selected', lambda *_a: self._save())
        group.add(self.server_row)
        self.what_row = Adw.ExpanderRow(title=_('What is sent'))
        self.auto_row = Adw.SwitchRow(
            title=_('Send automatically'),
            subtitle=_('After each import, and whenever the network '
                       'allows'))
        self.photos_row = Adw.SwitchRow(title=_('Photos'))
        self.videos_row = Adw.SwitchRow(title=_('Videos'))
        self.sounds_row = Adw.SwitchRow(title=_('Sounds'))
        for row in (self.auto_row, self.photos_row, self.videos_row,
                    self.sounds_row):
            row.connect('notify::active', lambda *_a: self._save())
            self.what_row.add_row(row)
        self.what_row.add_row(Adw.ActionRow(
            title=_('Order'), subtitle=_order_text(), use_markup=False,
            subtitle_lines=0, css_classes=['property']))
        group.add(self.what_row)
        return group

    def _save(self) -> None:
        if self._loading or self.service is None:
            return
        settings = self.service.settings(self.project)
        index = self.server_row.get_selected()
        settings.destination = (self._ids[index]
                                if 0 <= index < len(self._ids) else '')
        settings.auto = self.auto_row.get_active()
        # Only the chosen ones, as set in an earlier version: kept until
        # the switch is used.
        if self.photos_row.get_active() != (settings.photos != 'none'):
            settings.photos = PHOTOS[0] if self.photos_row.get_active() \
                else 'none'
        settings.videos = self.videos_row.get_active()
        settings.sounds = self.sounds_row.get_active()
        self.service.set_settings(self.project, settings)
        self._show_state()

    def _show_what(self, settings) -> None:
        """The settings of the sending, said on their folded row."""
        kinds = []
        if settings.photos != 'none':
            kinds.append(_('chosen photos') if settings.photos == 'chosen'
                         else _('photos'))
        if settings.videos:
            kinds.append(_('videos'))
        if settings.sounds:
            kinds.append(_('sounds'))
        self.what_row.set_subtitle(
            (_('Automatically') if settings.auto else _('By hand'))
            + ' · ' + (' · '.join(kinds) or _('project data only')))

    # -- state ------------------------------------------------------------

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
        self.auto_row.set_active(settings.auto)
        self.photos_row.set_active(settings.photos != 'none')
        self.videos_row.set_active(settings.videos)
        self.sounds_row.set_active(settings.sounds)
        self._loading = False
        self._show_state()

    def _on_changed(self, _service, uuid: str) -> None:
        if uuid != self.project.uuid or not self.get_mapped():
            return
        if self.service.running == uuid and self.bar.get_visible():
            self._show_progress()       # only the progress moved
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
        self._show_sent(summary, service.state(self.project), True)
        self._show_verdict(self._server_name(), True, summary,
                           service.settings(self.project), '', '')

    def _server_name(self) -> str:
        """The project's server, '' without one."""
        service = self.service
        found = service.destination(
            service.settings(self.project).destination)
        return found.name if found is not None else ''

    def _show_sent(self, summary, state: dict, running: bool,
                   last: str = '') -> None:
        lines = [_files_of(summary)]
        older = len(summary.older)
        if older:
            lines.append(ngettext(
                '%d more in an earlier version, to be updated',
                '%d more in an earlier version, to be updated',
                older) % older)
        lines += [text for text in (last, _check_text(state)) if text]
        self.sent_row.set_subtitle('\n'.join(lines))
        self.alert.set_visible(_check_alarms(state))
        self.level.set_value(summary.fraction)
        self.percent.set_label(f'{summary.fraction:.0%}')
        for widget in (self.level, self.percent):
            widget.set_visible(bool(summary.todo_files) and not running)

    def _show_state(self) -> None:
        service = self.service
        project = self.project
        settings = service.settings(project)
        name = self._server_name()
        running = service.running == project.uuid
        received = None if name or running else service.received(project)
        self._mirror = received is not None
        self._show_what(settings)
        self.what_row.set_visible(bool(name))
        state = service.state(project) if name else {}
        self._summary = service.summary(project)
        summary = service.followed(project, self._summary)
        self._show_failed(state.get('failed') or {})
        self.send_button.set_visible(bool(name) and not running
                                     and summary.todo_files > 0)
        self.send_button.set_sensitive(summary.can_send)
        self.stop_button.set_visible(running)
        self.add_button.set_visible(False)
        if received is not None:
            self._show_mirror(received, summary)
            return
        if not name and not running:
            self._show_nowhere(summary)
            return
        waiting = service.why_waiting()
        if not waiting and summary.away:
            waiting = disks.plug_to_send(set(summary.away.values()))
        # Under way again: what the last sending said is no longer so.
        error = '' if running else state.get('error') or ''
        at = _when(state.get('at') or '')
        last = _('Last sent: %s') % at if at else _('Never sent')
        up_to_date = self._show_verdict(name, running, summary, settings,
                                        error, waiting, last)
        self.sent_row.set_title(_('On %s') % name if name
                                else _('On the server'))
        self._show_sent(summary, state, running,
                        '' if up_to_date else last)

    def _show_failed(self, failed: dict) -> None:
        for child in self._failed:
            self.failed_row.remove(child)
        self._failed = []
        self.failed_row.set_visible(bool(failed))
        if not failed:
            return
        self.failed_row.set_subtitle(ngettext('%d file', '%d files',
                                              len(failed)) % len(failed))
        names = {m.uuid: m.rel_path.rpartition('/')[2]
                 for m in self.window.db.media(self.project.id)}
        for key, why in list(failed.items())[:100]:
            row = Adw.ActionRow(
                title=names.get(key.split(':')[0], key), subtitle=why,
                use_markup=False)
            self.failed_row.add_row(row)
            self._failed.append(row)

    def _show_nowhere(self, summary) -> None:
        """No server: what there is here, and where to choose one."""
        some = bool(self.service.destinations())
        self.add_button.set_visible(not some)
        self._tell('dim-label', 'network-server-symbolic',
                   _('Not copied to a server'),
                   _('Choose a server below') if some
                   else _('None is set up yet'))
        self._only_figures(_('On this computer'),
                           _files(summary.local_files, summary.local_bytes))

    def _only_figures(self, title: str, text: str) -> None:
        self.sent_row.set_title(title)
        self.sent_row.set_subtitle(text)
        self.alert.set_visible(False)
        self.level.set_visible(False)
        self.percent.set_visible(False)

    def _show_mirror(self, received: Received, summary) -> None:
        """This computer is where another one sends the project: nothing
        to send from here, what came is told."""
        project = self.project
        told = _files(len(received.keys), received.bytes)
        here = _files(summary.local_files, summary.local_bytes)
        figures = [told, _('Last received: %s') % _when(received.at)]
        if here != told:
            figures.insert(1, _('On this computer: %s') % here)
        self._only_figures(_('Received'), '\n'.join(figures))
        media = {m.uuid for m in self.window.db.media(project.id)}
        absent = self.service.gone_files(project)
        came = {key for key in received.keys
                if ':' not in key and key != 'project'}
        coming = len(absent - came)
        unfiled, why = self._unfiled(media, absent, came)
        sender = self._sender()
        active = self._last_activity(received)
        lines = []
        if unfiled:
            style, icon = 'warning', 'dialog-warning-symbolic'
            text = ngettext('%d media received waits to be filed',
                            '%d media received wait to be filed',
                            unfiled) % unfiled
            lines.append(why)
            if coming:
                lines.append(ngettext('%d media to come',
                                      '%d media to come', coming) % coming)
        elif coming and time.time() - active < RECEIVING_SECONDS:
            style, icon = 'accent', 'folder-download-symbolic'
            text = _('Receiving from %s…') % sender if sender \
                else _('Receiving from another computer…')
            lines.append(ngettext('%d media to come', '%d media to come',
                                  coming) % coming)
        elif coming:
            style, icon = 'warning', 'dialog-warning-symbolic'
            text = ngettext('%d media not received yet',
                            '%d media not received yet', coming) % coming
            since = _when(datetime.fromtimestamp(
                active, timezone.utc).isoformat())
            lines.append(
                _('Nothing came since %(when)s: see this page on '
                  '%(computer)s') % {'when': since, 'computer': sender}
                if sender else
                _('Nothing came since %s: see this page on the other '
                  'computer') % since)
        else:
            style, icon = 'success', 'computer-symbolic'
            text = _('This computer is the mirror')
            lines.append(_('Everything %s sends is here') % sender if sender
                         else _('Everything the other computer sends is '
                                'here'))
        own = len(media - absent - came)
        if own:
            lines.append(ngettext(
                '%d media of this computer is not sent anywhere',
                '%d media of this computer are not sent anywhere', own)
                % own)
        self._tell(style, icon, text, '\n'.join(lines))
        if style == 'accent':
            self.bar.set_visible(True)
            self.bar.set_fraction(1 - coming / len(media))

    def _unfiled(self, media: set[str], absent: set[str],
                 came: set[str]) -> tuple[int, str]:
        """The media of this project received but not filed in this
        computer's folders, and why (`CloudService.waiting` counts those
        of every project)."""
        waiting = self.service.waiting
        found, reasons = 0, []
        if waiting.get(NO_FOLDER) and absent & came:
            found += len(absent & came)
            reasons.append(_('The folder of their kind is not there (a disk '
                             'unplugged?)'))
        if waiting.get(NOT_KNOWN) and came - media:
            found += len(came - media)
            reasons.append(_('Their description has not been synchronised '
                             'yet'))
        return found, '\n'.join(reasons)

    def _last_activity(self, received: Received) -> float:
        """When something last came. The manifest is written only every
        50 MB: a big video shows by its file being written."""
        times = [datetime.fromisoformat(received.at).timestamp()]
        for top in self.service.mirror_folders():
            folder = local_media_folder(Path(top), self.project.uuid)
            for partial in folder.rglob('.*.part'):
                try:
                    times.append(partial.stat().st_mtime)
                except OSError:
                    pass            # arrived meanwhile
        return max(times)

    def _sender(self) -> str:
        """The name of the other computer, '' when there are several (or
        none known): the mirror does not say which one sends."""
        db = self.window.db
        sync = getattr(self.window.get_application(), 'sync', None)
        destination = sync.destination if sync is not None else None
        others = list_devices(cloud_sync.cache_dir(destination),
                              device_id(db)) if destination else []
        return others[0].name if len(others) == 1 else ''

    def _show_progress(self) -> None:
        """The sending under way: nothing is counted again."""
        done, total = self.service.progress
        self.bar.set_visible(True)
        self.bar.set_fraction(done / total if total else 0)
        self.verdict_detail.set_label(
            ngettext('%(count)d file left · %(size)s',
                     '%(count)d files left · %(size)s', self._left)
            % {'count': self._left,
               'size': GLib.format_size(max(0, total - done))})

    def _show_verdict(self, name: str, running: bool, summary, settings,
                      error: str, waiting: str, last: str = '') -> bool:
        """One coloured sentence: is everything on the server `name`?
        Whether it is."""
        todo = summary.todo_files
        if running:
            self._left = todo - len(summary.away)
            self._tell('accent', 'send-to-symbolic',
                       _('Sending to %s…') % name if name
                       else _('Sending…'), '')
            self.verdict_detail.set_visible(True)
            self._show_progress()
            return False
        if error:
            self._tell('error', 'dialog-error-symbolic',
                       _('The copy to %s is failing') % name,
                       '\n'.join(t for t in (error, todo and waiting) if t))
        elif summary.failed:
            self._tell('error', 'dialog-error-symbolic', ngettext(
                '%d file could not be sent', '%d files could not be sent',
                summary.failed) % summary.failed, '\n'.join(t for t in (
                    _('They will be tried again; see below why.'),
                    todo and waiting) if t))
        elif todo:
            absent = todo - len(summary.older)
            # Changed here since they were sent: a copy is there.
            text = ngettext(
                '%(count)d file is not on %(server)s yet',
                '%(count)d files are not on %(server)s yet', absent) \
                % {'count': absent, 'server': name} if absent else ngettext(
                '%(count)d file on %(server)s is to be updated',
                '%(count)d files on %(server)s are to be updated', todo) \
                % {'count': todo, 'server': name}
            self._tell('warning', 'dialog-warning-symbolic', text,
                       f'{GLib.format_size(summary.todo_bytes)} · ' + (
                           waiting or (_('sent automatically')
                                       if settings.auto else
                                       _('not sent automatically'))))
        else:
            self._tell('success', 'object-select-symbolic',
                       _('Everything is on %s') % name, last)
            return True
        return False

    def _tell(self, style: str, icon: str, text: str, detail: str) -> None:
        for widget in (self.icon, self.verdict):
            for name in STYLES:
                widget.remove_css_class(name)
            widget.add_css_class(style)
        self.icon.set_from_icon_name(icon)
        self.verdict.set_label(text)
        self.verdict_detail.set_label(detail)
        self.verdict_detail.set_visible(bool(detail))
        self.verdict_detail.set_selectable(style == 'error')
        self.bar.set_visible(False)

    def _send(self) -> None:
        self.window.flush()
        self.service.run(self.project, force=True)
        self._show_state()
