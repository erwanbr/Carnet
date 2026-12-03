# checkin_ui.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Check-ins in the interface (see `checkin`, `checkin_service`): the
"I'm safe" card at the top of the dashboard, and the groups of
Preferences › Safety (one's own check-ins, the computer that watches)."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, GObject, Gtk

from . import checkin
from .checkin_service import (guard_command, guard_installed, install_guard,
                              remove_guard)
from .sync import device_id
from .sync_service import sync_destination


def when(text: str) -> str:
    moment = checkin.parse(text)
    return moment.astimezone().strftime('%a %x, %H:%M') if moment else ''


class CheckinCard(Gtk.Box):
    """At the top of the dashboard while check-ins are on."""

    def __init__(self, window):
        super().__init__(spacing=12, css_classes=['card', 'checkin-card'],
                         margin_top=18, margin_start=24, margin_end=24)
        self.window = window
        self.service = window.get_application().checkin
        self.icon = Gtk.Image(icon_name='security-high-symbolic',
                              pixel_size=24, margin_start=14)
        self.label = Gtk.Label(xalign=0, hexpand=True, wrap=True,
                               margin_top=10, margin_bottom=10)
        self.home = Gtk.Button(label=_('Back home'), valign=Gtk.Align.CENTER,
                               css_classes=['flat'],
                               tooltip_text=_('No more check-ins, no '
                                              'alert'))
        self.home.connect('clicked', lambda _b: self._act(self.service.stop))
        self.button = Gtk.Button(label=_("I'm safe"), margin_end=12,
                                 valign=Gtk.Align.CENTER,
                                 css_classes=['suggested-action', 'pill'])
        self.button.connect('clicked', lambda _b: self._act(self.service.safe))
        for widget in (self.icon, self.label, self.home, self.button):
            self.append(widget)
        self.service.connect('changed', lambda *_a: self.refresh())
        GLib.timeout_add_seconds(60, self._tick)
        self.refresh()

    def _tick(self) -> bool:
        if self.get_root() is None:
            return GLib.SOURCE_REMOVE
        self.refresh()
        return GLib.SOURCE_CONTINUE

    def refresh(self) -> None:
        service = self.service
        self.set_visible(service.enabled)
        if not service.enabled:
            return
        missing = service.ready()
        until = checkin.parse(service.until)
        now = datetime.now(timezone.utc)
        for name in ('late', 'soon'):
            self.remove_css_class(name)
        if missing:
            text = missing
        elif until is None:
            text = ngettext(
                "Check-ins: say \"I'm safe\" at least every %d hour; if "
                'you do not, the computer that watches alerts.',
                "Check-ins: say \"I'm safe\" at least every %d hours; if "
                'you do not, the computer that watches alerts.',
                service.hours) % service.hours
        elif now > until:
            text = _('Check-in late since %s: the alert may have gone. '
                     "Say \"I'm safe\".") % when(service.until)
            self.add_css_class('late')
        else:
            text = _('Next check-in before %s') % when(service.until)
            if until - now < timedelta(hours=2):
                self.add_css_class('soon')
        self.label.set_label(text)
        self.button.set_sensitive(not missing)
        self.home.set_visible(until is not None and not missing)

    def _act(self, action) -> None:
        self.button.set_sensitive(False)

        def done(error: str) -> None:
            self.button.set_sensitive(True)
            if error:
                self.window.toast(_('The check-in could not be sent: %s')
                                  % error)
            elif self.service.until:
                self.window.toast(_('Check-in sent'))
        action(done)


class CheckinGroup(Adw.PreferencesGroup):
    """One's own check-ins (Preferences › Safety)."""

    def __init__(self, dialog):
        super().__init__(
            title=_('Check-ins'),
            description=_("During a reportage, say \"I'm safe\" from the "
                          'dashboard: if the next one does not come in '
                          'time, the computer that watches alerts your '
                          'newsroom or your family.'))
        self.db = dialog.db
        self.service = dialog.app.checkin
        switch = Adw.SwitchRow(title=_('Check in during reportages'))
        switch.set_active(self.service.enabled)
        switch.connect('notify::active', self._on_switch)
        hours = Adw.ComboRow(
            title=_('Next check-in within'), model=Gtk.StringList.new(
                [ngettext('%d hour', '%d hours', h) % h
                 for h in checkin.HOURS]))
        hours.set_selected(checkin.HOURS.index(self.service.hours))
        hours.connect('notify::selected', lambda r, _p: self.db.set_setting(
            'checkin_hours', str(checkin.HOURS[r.get_selected()])))
        switch.bind_property('active', hours, 'sensitive',
                             GObject.BindingFlags.SYNC_CREATE)
        self.add(switch)
        self.add(hours)

    def _on_switch(self, row, _param) -> None:
        self.db.set_setting('checkin_enabled',
                            '1' if row.get_active() else '0')
        self.service.emit('changed')


class GuardGroup(Adw.PreferencesGroup):
    """The computer that watches over the check-ins (`carnet guard`)."""

    def __init__(self, dialog):
        super().__init__(
            title=_('Watching over'),
            description=_('On a computer that stays home, switched on: '
                          'every quarter of an hour it reads the check-ins '
                          'of your other computers on the server, and '
                          'alerts once when one did not come. The alert '
                          'goes through ntfy: install the ntfy app on the '
                          'phones to alert, and subscribe them to the '
                          'address below.'))
        self.dialog = dialog
        self.db = dialog.db
        self.switch = Adw.SwitchRow(
            title=_('This computer watches over the check-ins'))
        self.switch.set_active(guard_installed())
        self.switch.connect('notify::active', self._on_switch)
        self.address = Adw.EntryRow(title=_('Alert address (ntfy)'),
                                    show_apply_button=True)
        self.address.set_text(self.db.get_setting('guard_address'))
        self.address.connect('apply', lambda r: self.db.set_setting(
            'guard_address', r.get_text().strip()))
        new = Gtk.Button(icon_name='view-refresh-symbolic',
                         valign=Gtk.Align.CENTER, css_classes=['flat'],
                         tooltip_text=_('A new secret address'))
        new.connect('clicked', lambda _b: self._new_address())
        self.address.add_suffix(new)
        test = Adw.ButtonRow(title=_('Send a test alert'),
                             start_icon_name='dialog-warning-symbolic')
        test.connect('activated', lambda _r: self._test())
        self.others = Adw.ActionRow(title=_('Last check-ins'),
                                    subtitle=_('Not looked at yet'),
                                    subtitle_lines=4)
        look = Gtk.Button(icon_name='view-refresh-symbolic',
                          valign=Gtk.Align.CENTER, css_classes=['flat'],
                          tooltip_text=_('Look now'))
        look.connect('clicked', lambda _b: self._look())
        self.others.add_suffix(look)
        for row in (self.switch, self.address, test, self.others):
            self.add(row)

    def _toast(self, text: str) -> None:
        self.dialog.add_toast(Adw.Toast(title=text))

    def _on_switch(self, row, _param) -> None:
        if row.get_active() == guard_installed():
            return
        error = install_guard(guard_command()) if row.get_active() \
            else remove_guard()
        if error:
            self._toast(_('systemd: %s') % error)
        if not self.db.get_setting('guard_address') and row.get_active():
            self._new_address()

    def _new_address(self) -> None:
        address = checkin.new_topic()
        self.address.set_text(address)
        self.db.set_setting('guard_address', address)

    def _test(self) -> None:
        address = self.address.get_text().strip()
        if not address:
            self._new_address()
            address = self.address.get_text().strip()

        def work() -> None:
            error = ''
            try:
                checkin.alert(address, _('Carnet: test alert'),
                              _('Alerts from Carnet will look like this.'))
            except OSError as failure:
                error = str(failure)
            GLib.idle_add(self._toast, error and _('Not sent: %s') % error
                          or _('Test alert sent'))
        threading.Thread(target=work, daemon=True).start()

    def _look(self) -> None:
        service = self.dialog.app.checkin
        destination = sync_destination(self.db)
        if destination is None or service.ready():
            self.others.set_subtitle(service.ready())
            return
        own = device_id(self.db)
        self.others.set_subtitle(_('Looking…'))

        def work() -> None:
            text = ''
            try:
                found = [c for c in checkin.read_all(
                    destination, service._keys(destination))
                    if c.device != own]
                lines = []
                for said in found:
                    state = _('back home') if said.stopped else (
                        _('late') if checkin.overdue(said)
                        else _('due before %s') % when(said.until))
                    lines.append(f'{said.name}: {state}')
                text = '\n'.join(lines) or _('No check-in on the server')
            except Exception as failure:    # noqa: BLE001 - shown
                text = str(failure)
            GLib.idle_add(self.others.set_subtitle, text)
        threading.Thread(target=work, daemon=True).start()
