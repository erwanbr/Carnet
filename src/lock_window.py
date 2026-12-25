# lock_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Locking Carnet: the lock window, the password dialog, the guard.

The guard locks Carnet when it starts, after a time without activity,
when the screen locks, and on demand (Ctrl+L). While locked, the other
windows are hidden and only the password brings them back.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from gettext import gettext as _

from gi.repository import Adw, Gio, GLib, Gtk

from .lock import MINIMUM_LENGTH, check_password, hash_password, wait_after

CHECK_SECONDS = 20
# Minutes without activity before locking (0: never).
DELAYS = (0, 5, 15, 30, 60)


class LockWindow(Adw.ApplicationWindow):
    """Asks for the password; `on_unlock` runs once it is right."""

    def __init__(self, app, on_unlock: Callable[[], None]):
        super().__init__(application=app, title=_('Carnet is locked'),
                         default_width=440, default_height=560)
        self._on_unlock = on_unlock
        self._unlocked = False
        # Closing it without the password quits Carnet (its other windows
        # are hidden and would stay so).
        self.connect('close-request', self._on_close_request)
        self._failures = 0
        self._blocked_until = 0.0

        self.password = Adw.PasswordEntryRow(title=_('Password'))
        self.password.connect('entry-activated', lambda _r: self._try())
        group = Adw.PreferencesGroup()
        group.add(self.password)
        self.error = Gtk.Label(css_classes=['error', 'caption'],
                               visible=False, wrap=True)
        unlock = Gtk.Button(label=_('Unlock'), halign=Gtk.Align.CENTER,
                            css_classes=['suggested-action', 'pill'])
        unlock.connect('clicked', lambda _b: self._try())
        self.unlock_button = unlock
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for widget in (group, self.error, unlock):
            box.append(widget)
        page = Adw.StatusPage(icon_name='system-lock-screen-symbolic',
                              title=_('Carnet is locked'),
                              description=_('Type your password to see '
                                            'your reportages.'),
                              child=Adw.Clamp(maximum_size=320, child=box))
        toolbar = Adw.ToolbarView(content=page)
        toolbar.add_top_bar(Adw.HeaderBar(
            title_widget=Gtk.Label(label='')))
        self.set_content(toolbar)
        self.set_focus(self.password)

    def _try(self) -> None:
        if time.monotonic() < self._blocked_until:
            return
        stored = self.get_application().db.get_setting('lock_hash')
        if check_password(self.password.get_text(), stored):
            self.password.set_text('')
            self._unlocked = True
            self._on_unlock()
            GLib.idle_add(self._close_later)
            return
        self._failures += 1
        self.password.set_text('')
        wait = wait_after(self._failures)
        self.error.set_label(_('Wrong password') if not wait else
                             _('Wrong password: wait %d seconds') % wait)
        self.error.set_visible(True)
        if wait:
            self._blocked_until = time.monotonic() + wait
            self.unlock_button.set_sensitive(False)
            GLib.timeout_add_seconds(wait, self._unblock)

    def _close_later(self) -> bool:
        self.close()
        return GLib.SOURCE_REMOVE

    def _on_close_request(self, _window) -> bool:
        if not self._unlocked:
            self.get_application().quit()
        return False

    def _unblock(self) -> bool:
        self.unlock_button.set_sensitive(True)
        self.error.set_label(_('Wrong password'))
        return GLib.SOURCE_REMOVE


class PasswordDialog(Adw.Dialog):
    """Choose (or change, or remove) the password.

    `on_done(hash)` receives the new hash, or '' when removed.
    """

    def __init__(self, current: str, on_done: Callable[[str], None],
                 remove: bool = False):
        title = (_('Remove the password') if remove else
                 _('Change the password') if current else
                 _('Choose a password'))
        super().__init__(title=title, content_width=420)
        self._current = current
        self._remove = remove
        self._on_done = on_done

        header = Adw.HeaderBar(show_start_title_buttons=False,
                               show_end_title_buttons=False)
        cancel = Gtk.Button(label=_('Cancel'))
        cancel.connect('clicked', lambda _b: self.close())
        self.ok = Gtk.Button(label=_('Remove') if remove else _('Save'),
                             sensitive=False,
                             css_classes=['destructive-action' if remove
                                          else 'suggested-action'])
        self.ok.connect('clicked', lambda _b: self._done())
        header.pack_start(cancel)
        header.pack_end(self.ok)

        group = Adw.PreferencesGroup(description=None if remove else _(
            'At least %d characters. There is no way to find a forgotten '
            'password: write it down somewhere safe.') % MINIMUM_LENGTH)
        self.old = Adw.PasswordEntryRow(title=_('Current password'))
        self.new = Adw.PasswordEntryRow(title=_('New password'))
        self.again = Adw.PasswordEntryRow(title=_('New password again'))
        rows = []
        if current:
            rows.append(self.old)
        if not remove:
            rows += [self.new, self.again]
        for row in rows:
            group.add(row)
            row.connect('changed', lambda _r: self._validate())
            row.connect('entry-activated', lambda _r: self._done())
        self.message = Gtk.Label(css_classes=['error', 'caption'],
                                 wrap=True, visible=False, margin_top=12)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=12,
                      margin_bottom=24, margin_start=24, margin_end=24)
        box.append(group)
        box.append(self.message)
        toolbar = Adw.ToolbarView(content=box)
        toolbar.add_top_bar(header)
        self.set_child(toolbar)
        self.set_focus(rows[0])

    def _validate(self) -> bool:
        ok = not self._current or bool(self.old.get_text())
        if not self._remove:
            new, again = self.new.get_text(), self.again.get_text()
            ok = ok and len(new) >= MINIMUM_LENGTH and new == again
        self.ok.set_sensitive(ok)
        return ok

    def _done(self) -> None:
        if not self._validate():
            return
        if self._current and not check_password(self.old.get_text(),
                                                self._current):
            self.message.set_label(_('The current password is wrong'))
            self.message.set_visible(True)
            return
        self._on_done('' if self._remove
                      else hash_password(self.new.get_text()))
        self.close()


class LockGuard:
    """Locks the application: at start, when idle, with the screen."""

    def __init__(self, app):
        self.app = app
        self.locked = False
        self._hidden: list[Gtk.Window] = []
        self._last_activity = time.monotonic()
        GLib.timeout_add_seconds(CHECK_SECONDS, self._check_idle)
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            bus.signal_subscribe(
                None, 'org.gnome.ScreenSaver', 'ActiveChanged',
                '/org/gnome/ScreenSaver', None, Gio.DBusSignalFlags.NONE,
                self._on_screensaver)
        except GLib.Error:
            pass        # no session bus: no locking with the screen

    @property
    def enabled(self) -> bool:
        return bool(self.app.db.get_setting('lock_hash'))

    def watch(self, window: Gtk.Window) -> None:
        """Count input in this window as activity."""
        controller = Gtk.EventControllerLegacy()
        controller.connect('event', self._on_event)
        window.add_controller(controller)

    def _on_event(self, _controller, _event) -> bool:
        self._last_activity = time.monotonic()
        return False

    def _check_idle(self) -> bool:
        try:
            minutes = int(self.app.db.get_setting('lock_after', '0'))
        except ValueError:
            minutes = 0
        if self.enabled and not self.locked and minutes and \
                time.monotonic() - self._last_activity > minutes * 60:
            self.lock()
        return GLib.SOURCE_CONTINUE

    def _on_screensaver(self, _bus, _sender, _path, _interface, _signal,
                        parameters) -> None:
        active = parameters.unpack()[0]
        if active and self.enabled and \
                self.app.db.get_setting('lock_with_screen', '1') == '1':
            self.lock()

    def lock(self, then: Callable[[], None] | None = None) -> None:
        """Hide every window until the password is typed."""
        if not self.enabled or self.locked:
            if then is not None and not self.locked:
                then()
            return
        self.locked = True
        self.app.set_locked(True)
        self.app.flush_windows()
        self._hidden = [w for w in self.app.get_windows()
                        if not isinstance(w, LockWindow) and w.get_visible()]
        window = LockWindow(self.app, lambda: self._unlocked(then))
        window.present()
        for hidden in self._hidden:
            hidden.set_visible(False)

    def _unlocked(self, then: Callable[[], None] | None) -> None:
        self.locked = False
        self.app.set_locked(False)
        self._last_activity = time.monotonic()
        # Once the lock window is gone (not while it is being drawn).
        GLib.idle_add(self._show_again, then)

    def _show_again(self, then: Callable[[], None] | None) -> bool:
        for window in self._hidden:
            window.present()
        self._hidden = []
        if then is not None:
            then()
        return GLib.SOURCE_REMOVE
