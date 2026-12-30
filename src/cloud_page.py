# cloud_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Cloud of a project, opened from its row in Storage & Cloud (see
`copies_dialog`): where it is copied, and how far it got.

What there is to know first, in one sentence and its button; then the
figures, what could not be sent, and the settings.

The server and what is sent are settings of this computer (see
`cloud_service`); the servers themselves are set up in Preferences ›
Cloud.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gio, GLib, GObject, Gtk

from . import cloud_sync, disks, xmp
from .cloud import local_media_folder, mirror_root, read_placed_here
from .cloud_service import (NO_FOLDER, NOT_KNOWN, PHOTOS, Received,
                            own_mirrors)
from .sync import device_id, list_devices
from .widgets import follow


LOOK_SECONDS = 3                # what comes to a mirror, looked at again
COUNT_SECONDS = 60              # and all of the project counted again
# Without anything new for so long, a mirror is no longer receiving:
QUIET_SECONDS = 30              # after a file
QUIET_LISTED_SECONDS = 10       # after the manifest: written last of all
QUIET_PARTIAL_SECONDS = 15      # a file half there grows, or was cut
QUIET_WHOLE_SECONDS = 2 * 60    # all there: its content is checked
COUNTED = 0.01                  # of a sending: less cannot be seen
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


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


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


@dataclass
class Coming:
    """What is seen of a sending in the folder of a mirror: its manifest
    is only written every 50 MB, and at the end."""

    manifest: float = 0.0       # when it was written
    # Whole files there the manifest does not list yet: key -> bytes.
    files: dict[str, int] = field(default_factory=dict)
    partial: float = 0.0        # when a file half there last grew
    whole: bool = False         # and it has all its bytes
    file: float = 0.0           # when a whole one last came
    # When a sidecar already filed last changed: updated by the sending,
    # or by a program here.
    filed: float = 0.0

    @property
    def listed_at(self) -> str:
        """As `Received.at`."""
        return _iso(self.manifest)

    @property
    def at(self) -> str:
        return _iso(max(self.manifest, self.file))

    def busy(self, going: bool) -> bool:
        """Is a sending under way (`going`: it was a moment ago)? Between
        two files there is no more than a moment; when it ends or is
        stopped the manifest comes last, when it is cut nothing does: a
        file half there stays so, older than any manifest since."""
        now = time.time()
        file = max(self.file, self.filed) if going else self.file
        quiet = QUIET_SECONDS if file > self.manifest \
            else QUIET_LISTED_SECONDS
        growing = QUIET_WHOLE_SECONDS if self.whole \
            else QUIET_PARTIAL_SECONDS
        return (self.partial > self.manifest
                and now - self.partial < growing) or \
            now - max(self.manifest, file) < quiet


def expected_files(media) -> dict[str, str]:
    """The files another computer may send of these media: their path in
    the project -> their key in the manifest."""
    found = {}
    for item in media:
        found[item.rel_path] = item.uuid
        path = Path(item.rel_path)
        for sidecar in (xmp.sidecar_path(path),
                        xmp.darktable_sidecar_path(path)):
            found.setdefault(str(sidecar), f'{item.uuid}:{sidecar.name}')
    return found


def look_at_mirror(tops: list[Path], project: str,
                   expected: dict[str, str],
                   sizes: dict[str, int] | None = None) -> Coming | None:
    """What came of a project into the mirrors of this computer, by their
    files (None: nothing ever did); `sizes`: those of its media. Only
    reads the disk, in any thread."""
    sizes = sizes or {}
    for top in tops:
        folder = mirror_root(top) / project
        try:
            written = (folder / 'manifest').stat().st_mtime
            files = json.loads((folder / 'manifest').read_bytes())['files']
            # By their path too: of a RAW and its JPEG, one has the XMP.
            listed = set(files) | {
                expected.get(str(entry.get('path')).removeprefix('media/'))
                for entry in files.values()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        seen = Coming(written)

        def look(path: str, name: str, key: str | None) -> None:
            partial = name.startswith('.') and name.endswith('.part')
            if not partial and (key is None or key in listed):
                return
            try:
                info = os.stat(path)
            except OSError:
                return              # placed or finished meanwhile
            if partial:
                if info.st_mtime > seen.partial:
                    size = sizes.get(name[1:-len('.part')], 0)
                    seen.partial = info.st_mtime
                    seen.whole = 0 < size <= info.st_size
            else:
                seen.file = max(seen.file, info.st_mtime)
                seen.files[key] = info.st_size

        def look_in(place: str | Path) -> None:
            try:
                names = os.listdir(place)
            except OSError:
                return              # a disk unplugged
            for name in names:
                look(os.path.join(place, name), name, None)

        look_in(folder)             # the project's data
        received = local_media_folder(top, project)
        for place, _folders, names in os.walk(received):
            for name in names:
                path = os.path.join(place, name)
                look(path, name,
                     expected.get(os.path.relpath(path, received)))
        # The sidecars of the media already filed are updated there.
        placed = read_placed_here(folder)
        for place in {os.path.dirname(path) for path in placed.values()}:
            look_in(place)
        for key, path in placed.items():
            if ':' in key:
                try:
                    seen.filed = max(seen.filed, os.stat(path).st_mtime)
                except OSError:
                    pass
        return seen
    return None


def show_moved(bar: Gtk.ProgressBar, fraction: float) -> None:
    """The bar of a sending. Its bytes are counted: hundreds of small
    files go before anything is seen, the bar moves to and fro then."""
    if fraction < COUNTED:
        bar.pulse()
    else:
        bar.set_fraction(fraction)


class StateCard(Adw.PreferencesRow):
    """One coloured sentence (green, orange, red, blue), what to know of
    it under, a bar when something moves; `buttons` at its end."""

    def __init__(self, *buttons: Gtk.Widget):
        super().__init__(activatable=False, focusable=False)
        self.icon = Gtk.Image(pixel_size=28, valign=Gtk.Align.CENTER)
        self.verdict = Gtk.Label(xalign=0, wrap=True,
                                 css_classes=['title-4'])
        self.detail = Gtk.Label(xalign=0, wrap=True,
                                css_classes=['dim-label'])
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                        hexpand=True, valign=Gtk.Align.CENTER)
        texts.append(self.verdict)
        texts.append(self.detail)
        line = Gtk.Box(spacing=14)
        for widget in (self.icon, texts, *buttons):
            line.append(widget)
        self.bar = Gtk.ProgressBar(visible=False)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                       margin_top=14, margin_bottom=14, margin_start=14,
                       margin_end=14)
        card.append(line)
        card.append(self.bar)
        self.set_child(card)

    def tell(self, style: str, icon: str, text: str, detail: str,
             fraction: float | None = None) -> None:
        for widget in (self.icon, self.verdict):
            for name in STYLES:
                widget.remove_css_class(name)
            widget.add_css_class(style)
        self.icon.set_from_icon_name(icon)
        self.verdict.set_label(text)
        self.detail.set_label(detail)
        self.detail.set_visible(bool(detail))
        self.detail.set_selectable(style == 'error')
        self.bar.set_visible(fraction is not None)
        self.bar.set_fraction(fraction or 0)


@dataclass
class View:
    """What the Cloud page says, for those who say it shorter: the row
    of its server, and the one of Actions."""

    server: str = ''            # its name, '' for none
    sending: bool = False
    mirror: bool = False
    receiving: bool = False
    sender: str = ''            # who sends to this mirror, if known
    line: str = ''              # of the server's row
    failing: str = ''           # what went wrong
    waits: str = ''             # what a mirror waits for
    check: str = ''             # a check that found or failed
    fraction: float | None = None       # of what is under way
    came: frozenset[str] = frozenset()  # media another computer sent
    absent: frozenset[str] = frozenset()        # and those to come


class CloudPage(Adw.Bin):
    """A project's copy on a server. The window keeps it: read while
    someone shows what it says (`watch`), it tells them with `told`
    (whether only the progress moved)."""

    __gsignals__ = {
        'told': (GObject.SignalFlags.RUN_LAST, None, (bool,)),
    }

    def __init__(self, window, **kwargs):
        super().__init__(**kwargs)
        self.window = window
        self._watchers: set[str] = set()
        self._state: dict = {}      # of the sending, as last read
        self._waiting = ''          # why nothing is sent now
        self._auto = True
        self._came: frozenset[str] = frozenset()
        self.style = ''             # of the sentence shown
        self._loading = False
        self._summary = None        # as last read, the files looked at
        self._mirror = False        # shown as such
        self._left = 0              # files of the sending under way
        # On a mirror, as last counted; what came since is looked at apart.
        self._received: Received | None = None
        self._media: set[str] = set()
        self._sizes: dict[str, int] = {}        # of the media, by name
        self._absent: set[str] = set()
        self._expected: dict[str, str] = {}
        self._receiving = False     # as shown
        self._from = ''             # the computer sending
        self._changed_at = ''       # the project, when counted
        self._counted = 0.0
        self._looking = False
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
            # A disk or the network back (or gone): what waits is told anew.
            self._volumes = Gio.VolumeMonitor.get()
            for signal in ('mount-added', 'mount-removed'):
                follow(window, self._volumes, signal, self._on_reachable)
            follow(window, Gio.NetworkMonitor.get_default(),
                   'network-changed', self._on_reachable)
        self._timer = 0             # while it is watched

    @property
    def service(self):
        return getattr(self.window.get_application(), 'cloud', None)

    @property
    def project(self):
        return self.window.project

    @property
    def watched(self) -> bool:
        return bool(self._watchers)

    def watch(self, who: str) -> None:
        """`who` shows what this page says: followed until `rest`."""
        if self.service is None:
            return
        self._watchers.add(who)
        if not self._timer:
            self._timer = GLib.timeout_add_seconds(LOOK_SECONDS, self._look)
        self.refresh()

    def rest(self, who: str) -> None:
        self._watchers.discard(who)
        if not self._watchers and self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0

    def view(self) -> View:
        """What was last read, in short: no file is looked at."""
        service, summary = self.service, self._summary
        if service is None or summary is None:
            return View()
        name = self._server_name()
        found = View(name, service.running == self.project.uuid,
                     self._mirror, self._mirror and self._receiving,
                     self._from, came=self._came)
        if self._mirror:
            if self.style == 'warning':
                found.waits = self.verdict.get_label()
            found.absent = frozenset(self._absent)
            if self.bar.get_visible():
                found.fraction = self.bar.get_fraction()
            return found
        failed = len(self._state.get('failed') or {})
        if self._state.get('error'):
            found.failing = _('The copy to %s is failing') % name
        elif failed:
            found.failing = ngettext(
                '%d file could not be sent', '%d files could not be sent',
                failed) % failed
        elif self._state.get('verify_failed_at'):
            found.failing = _('The check of %s failed') % name
        elif _check_found(self._state) and summary.todo_files:
            bad = _check_found(self._state)     # until they are back
            found.failing = ngettext(
                '%(count)d file was missing on %(server)s',
                '%(count)d files were missing on %(server)s', bad) \
                % {'count': bad, 'server': name}
        if _check_alarms(self._state):
            found.check = _check_text(self._state)
        if found.sending:
            done, total = service.progress
            found.fraction = done / total if total else 0.0
            found.line = _('Sending… %s left') \
                % GLib.format_size(total - done) if total > done \
                else _('Sending…')
        elif self._state.get('error'):
            found.line = _('The copy is failing')
        elif failed:
            found.line = found.failing
        elif summary.todo_files:
            found.line = ngettext(
                '%(count)d file left · %(size)s',
                '%(count)d files left · %(size)s', summary.todo_files) % {
                    'count': summary.todo_files,
                    'size': GLib.format_size(summary.todo_bytes)}
            why = self._waiting or ('' if self._auto else
                                    _('not sent automatically'))
            if why:
                found.line += f'\n{why}'
        else:
            found.line = _('Everything is there')
        return found

    def _on_reachable(self, *_args) -> None:
        if self.watched:
            self._show_state()

    def _look(self) -> bool:
        """On a mirror nothing tells when files come or stop coming: its
        folder is looked at, in a thread."""
        service = self.service
        if self._looking or service is None or service.running or \
                self._server_name():
            return GLib.SOURCE_CONTINUE
        project = self.window.db.get_project(self.project.id)
        if project is None:
            return GLib.SOURCE_CONTINUE
        if self._mirror and (
                project.updated_at != self._changed_at
                or time.monotonic() - self._counted > COUNT_SECONDS):
            self._show_state()
            return GLib.SOURCE_CONTINUE
        self._looking = True
        tops = own_mirrors(self.window.db)
        expected, sizes = self._expected, self._sizes

        def work() -> None:
            seen = None
            try:
                seen = look_at_mirror(tops, project.uuid, expected, sizes)
            finally:
                GLib.idle_add(self._looked, seen)

        threading.Thread(target=work, daemon=True).start()
        return GLib.SOURCE_CONTINUE

    def _looked(self, seen: Coming | None) -> bool:
        self._looking = False
        if not self.watched or self._server_name():
            return GLib.SOURCE_REMOVE       # hidden, or a server chosen
        if (seen is not None) != self._mirror or (
                seen is not None and seen.listed_at != self._received.at):
            self._show_state()              # more is listed: counted
        elif seen is not None:
            self._show_mirror(seen)
            self.emit('told', False)
        return GLib.SOURCE_REMOVE

    # -- what is shown ----------------------------------------------------

    def _state_group(self) -> Adw.PreferencesGroup:
        """At a glance: up to date (green), behind (orange), failing
        (red), sending (blue); and what to do about it."""
        self.send_button = Gtk.Button(label=_('Send now'),
                                      valign=Gtk.Align.CENTER,
                                      css_classes=['suggested-action'])
        self.send_button.connect('clicked', lambda _b: self.send())
        self.stop_button = Gtk.Button(label=_('Stop'),
                                      valign=Gtk.Align.CENTER)
        self.stop_button.connect('clicked', lambda _b: self.service.stop())
        self.add_button = Gtk.Button(label=_('Add a server…'),
                                     valign=Gtk.Align.CENTER,
                                     action_name='app.preferences',
                                     css_classes=['suggested-action'])
        self.card = StateCard(self.send_button, self.stop_button,
                              self.add_button)
        self.icon, self.bar = self.card.icon, self.card.bar
        self.verdict, self.verdict_detail = self.card.verdict, \
            self.card.detail
        group = Adw.PreferencesGroup()
        group.add(self.card)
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
        if uuid != self.project.uuid or not self.watched:
            return
        if self.service.running == uuid and self.bar.get_visible():
            self._show_progress()       # only the progress moved
            self.emit('told', True)
            return
        self._show_state()

    def _on_received(self, _service) -> None:
        if self.watched:
            self.refresh()

    def _sent_more(self, _service, uuid: str) -> None:
        """Files arrived on the server (a sending goes on): counted
        without looking at those of this computer again."""
        service = self.service
        if uuid != self.project.uuid or service.running != uuid or \
                self._summary is None or not self.watched:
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
        self._read_state()
        self.emit('told', False)

    def _read_state(self) -> None:
        service = self.service
        project = self.project
        settings = service.settings(project)
        name = self._server_name()
        running = service.running == project.uuid
        received = None if name or running else service.received(project)
        self._mirror = received is not None
        self._show_what(settings)
        self.what_row.set_visible(bool(name))
        state = self._state = service.state(project) if name else {}
        self._waiting, self._auto = '', settings.auto
        self._came = frozenset()
        self._summary = service.summary(project)
        summary = service.followed(project, self._summary)
        self._show_failed(state.get('failed') or {})
        self.send_button.set_visible(bool(name) and not running
                                     and summary.todo_files > 0)
        self.send_button.set_sensitive(summary.can_send)
        self.stop_button.set_visible(running)
        self.add_button.set_visible(False)
        if received is not None:
            self._count_mirror(received)
            return
        if not name and not running:
            self._show_nowhere(summary)
            return
        waiting = service.why_waiting()
        if not waiting and summary.away:
            waiting = disks.plug_to_send(set(summary.away.values()))
        self._waiting = waiting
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

    def _count_mirror(self, received: Received) -> None:
        """What a mirror has of the project, and what is there of it."""
        db, project = self.window.db, self.project
        fresh = db.get_project(project.id)
        self._changed_at = fresh.updated_at if fresh is not None else ''
        self._counted = time.monotonic()
        media = db.media(project.id)
        self._received = received
        self._media = {m.uuid for m in media}
        self._absent = self.service.gone_files(project)
        self._expected = expected_files(media)
        self._sizes = {m.rel_path.rpartition('/')[2]: m.size for m in media}
        self._from = self._sender()
        seen = look_at_mirror(own_mirrors(db), project.uuid,
                              self._expected, self._sizes) or Coming()
        self._show_mirror(seen)

    def _show_mirror(self, seen: Coming) -> None:
        """This computer is where another one sends the project: nothing
        to send from here, what came is told. No file is read."""
        received, summary = self._received, self._summary
        media, absent, sender = self._media, self._absent, self._from
        new = {key: size for key, size in seen.files.items()
               if key not in received.keys}
        told = _files(len(received.keys) + len(new),
                      received.bytes + sum(new.values()))
        here = _files(summary.local_files, summary.local_bytes)
        since = _when(seen.at if seen.manifest else received.at)
        figures = [told, _('Last received: %s') % since]
        if here != told:
            figures.insert(1, _('On this computer: %s') % here)
        self._only_figures(_('Received'), '\n'.join(figures))
        came = {key for key in received.keys
                if ':' not in key and key != 'project'}
        self._came = frozenset(came | {k for k in new if ':' not in k})
        coming = len(absent - came - new.keys())
        unfiled, why = self._unfiled(media, absent, came)
        # All is here, but files the manifest does not list still come.
        more = bool(new or seen.partial or (
            self._receiving and seen.filed > seen.manifest))
        self._receiving = bool(coming or more) and not unfiled and \
            seen.busy(self._receiving)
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
        elif self._receiving:
            style, icon = 'accent', 'folder-download-symbolic'
            text = _('Receiving from %s…') % sender if sender \
                else _('Receiving from another computer…')
            if coming:
                lines.append(ngettext('%d media to come',
                                      '%d media to come', coming) % coming)
        elif coming:
            style, icon = 'warning', 'dialog-warning-symbolic'
            text = ngettext('%d media not received yet',
                            '%d media not received yet', coming) % coming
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
        own = len(media - absent - came - new.keys())
        if own:
            lines.append(ngettext(
                '%d media of this computer is not sent anywhere',
                '%d media of this computer are not sent anywhere', own)
                % own)
        self._tell(style, icon, text, '\n'.join(lines))
        if style == 'accent' and coming:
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
        show_moved(self.bar, done / total if total else 0)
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
        self.style = style
        self.card.tell(style, icon, text, detail)

    def send(self) -> None:
        self.window.flush()
        self.service.run(self.project, force=True)
        self._show_state()
