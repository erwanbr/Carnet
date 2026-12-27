# application_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Every installed application, to open a media with one of them.

The system's chooser leaves out those that do not say which files they
open, such as RapidRAW.
"""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from .opening import applications, other_applications
from .textutils import fold


class ApplicationDialog(Adw.Dialog):
    """`done` receives the id of the application chosen."""

    def __init__(self, kind: str, done: Callable[[str], None]) -> None:
        super().__init__(title=_('Open with'), content_width=420,
                         content_height=560)
        self._done = done
        self.search = Gtk.SearchEntry(
            placeholder_text=_('Search for an application'),
            margin_top=6, margin_bottom=12, margin_start=12, margin_end=12)
        self.search.connect('changed', lambda _e: self._filter())
        self.search.connect('activate', lambda _e: self._choose(
            self._first()))
        self.search.connect('stop-search', lambda _e: self.close())
        keys = Gtk.EventControllerKey()
        keys.connect('key-pressed', self._on_key)
        self.search.add_controller(keys)

        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['navigation-sidebar'])
        self._rows: list[Gtk.ListBoxRow] = []
        # Those that say they open this kind of file come first.
        for info in applications(kind) + other_applications(kind):
            row = self._row(info)
            self._rows.append(row)
            self.list.append(row)
        self.list.connect('row-activated', lambda _l, row: self._choose(row))

        self.stack = Gtk.Stack(vexpand=True)
        self.stack.add_named(Gtk.ScrolledWindow(
            child=self.list, hscrollbar_policy=Gtk.PolicyType.NEVER), 'list')
        self.stack.add_named(Adw.StatusPage(
            icon_name='system-search-symbolic', title=_('No results'),
            css_classes=['compact']), 'none')
        view = Adw.ToolbarView(content=self.stack)
        view.add_top_bar(Adw.HeaderBar())
        view.add_top_bar(self.search)
        self.set_child(view)
        # Once shown: the menu it comes from, closing, takes the focus.
        self.connect('map', lambda _d: GLib.idle_add(
            lambda: self.search.grab_focus() and False))
        self._filter()

    @staticmethod
    def _row(info: Gio.AppInfo) -> Gtk.ListBoxRow:
        box = Gtk.Box(spacing=12, margin_top=4, margin_bottom=4)
        icon = info.get_icon() or Gio.ThemedIcon.new(
            'application-x-executable')
        box.append(Gtk.Image(gicon=icon, pixel_size=32))
        box.append(Gtk.Label(label=info.get_name(), xalign=0,
                             ellipsize=Pango.EllipsizeMode.END))
        row = Gtk.ListBoxRow(child=box)
        row.choice, row.words = info.get_id(), fold(info.get_name())
        return row

    def _filter(self) -> None:
        words = fold(self.search.get_text()).split()
        for row in self._rows:
            row.set_visible(all(word in row.words for word in words))
        self.stack.set_visible_child_name(
            'list' if self._first() is not None else 'none')

    def _first(self) -> Gtk.ListBoxRow | None:
        return next((r for r in self._rows if r.get_visible()), None)

    def _on_key(self, _controller, keyval: int, _keycode: int,
                _state: Gdk.ModifierType) -> bool:
        first = self._first()
        if keyval != Gdk.KEY_Down or first is None:
            return False
        first.grab_focus()
        return True

    def _choose(self, row: Gtk.ListBoxRow | None) -> None:
        if row is not None:
            self.close()
            self._done(row.choice)
