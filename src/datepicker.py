# datepicker.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A row that opens a calendar to pick an optional date."""

from __future__ import annotations

from datetime import date
from gettext import gettext as _

from gi.repository import Adw, GLib, GObject, Gtk

from .dates import format_date


class DateRow(Adw.ActionRow):
    """A row with a button that opens a calendar popover.

    `value` is a datetime.date or None. Emits `changed` when it changes.
    """

    __gtype_name__ = 'CarnetDateRow'
    __gsignals__ = {'changed': (GObject.SignalFlags.RUN_LAST, None, ())}

    def __init__(self, title: str, **kwargs):
        super().__init__(title=title, **kwargs)
        self._value: date | None = None
        self._updating = False

        self.calendar = Gtk.Calendar()
        self.calendar.connect('day-selected', self._on_day_selected)

        today = Gtk.Button(label=_('Today'))
        today.connect('clicked', lambda _btn: self.set_value(date.today()))
        clear = Gtk.Button(label=_('Clear'))
        clear.connect('clicked', lambda _btn: self.set_value(None))
        buttons = Gtk.Box(spacing=6, homogeneous=True)
        buttons.append(today)
        buttons.append(clear)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      margin_top=6, margin_bottom=6,
                      margin_start=6, margin_end=6)
        box.append(self.calendar)
        box.append(buttons)

        self.button = Gtk.MenuButton(label=_('Not set'),
                                     valign=Gtk.Align.CENTER,
                                     popover=Gtk.Popover(child=box))
        self.add_suffix(self.button)
        self.set_activatable_widget(self.button)

    @property
    def value(self) -> date | None:
        return self._value

    def set_value(self, value: date | None) -> None:
        self._value = value
        if value is not None:
            self._updating = True
            self.calendar.select_day(GLib.DateTime.new_local(
                value.year, value.month, value.day, 0, 0, 0))
            self._updating = False
        self._refresh_label()
        self.emit('changed')

    def _refresh_label(self) -> None:
        label = format_date(self._value) if self._value else _('Not set')
        self.button.set_label(label)

    def _on_day_selected(self, calendar: Gtk.Calendar) -> None:
        if self._updating:
            return
        picked = calendar.get_date()
        self._value = date(picked.get_year(), picked.get_month(),
                           picked.get_day_of_month())
        self._refresh_label()
        self.emit('changed')
