# datepicker.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Rows for an optional date (a calendar) and an optional time (typed)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from gettext import gettext as _

from gi.repository import Adw, Gdk, GLib, GObject, Gtk

from .dates import format_date, parse_time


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


class _FilteredBuffer(Gtk.EntryBuffer):
    """The text of an entry that takes only what `accept` agrees to."""

    __gtype_name__ = 'CarnetFilteredBuffer'

    def __init__(self, accept: Callable[[str], bool]):
        super().__init__()
        self._accept = accept

    def do_insert_text(self, position: int, chars: str,
                       n_chars: int) -> int:
        if not self._accept(chars[:n_chars]):
            return 0
        return Gtk.EntryBuffer.do_insert_text(self, position, chars, n_chars)


class TimeRow(Adw.ActionRow):
    """A row with two number fields, hours and minutes, around a colon.

    Made to be typed in one go: 1430, 930, 14:30 and 9h30 all work, the
    minutes take over by themselves once the hours are complete. Both
    fields empty mean no time. Emits `changed` when it changes, and
    `entry-activated` when Enter is pressed.
    """

    __gtype_name__ = 'CarnetTimeRow'
    __gsignals__ = {
        'changed': (GObject.SignalFlags.RUN_LAST, None, ()),
        'entry-activated': (GObject.SignalFlags.RUN_LAST, None, ()),
    }

    def __init__(self, title: str, **kwargs):
        super().__init__(title=title, **kwargs)
        self._typed = False         # the change comes from an insertion
        self.hours = self._field(_('Hours'))
        self.minutes = self._field(_('Minutes'))

        # Shown when there is something to clear; its room is kept.
        self.clear = Gtk.Button(icon_name='edit-clear-symbolic',
                                tooltip_text=_('Clear'), can_focus=False,
                                valign=Gtk.Align.CENTER,
                                css_classes=['flat', 'circular'])
        self.clear.connect('clicked', self._on_clear)

        # A time reads from left to right in every language.
        box = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        box.set_direction(Gtk.TextDirection.LTR)
        box.append(self.hours)
        box.append(Gtk.Label(label=':', css_classes=['heading']))
        box.append(self.minutes)
        self.add_suffix(self.clear)
        self.add_suffix(box)
        self.set_activatable_widget(self.hours)

        self._watch_leave(self.hours, self._pad_hours)
        self._watch_leave(self, self._complete)
        keys = Gtk.EventControllerKey(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect('key-pressed', self._on_minutes_key)
        self.minutes.add_controller(keys)
        self._refresh_clear()

    def _field(self, name: str) -> Gtk.Entry:
        entry = Gtk.Entry(buffer=_FilteredBuffer(
                              lambda new: self._filter(entry, new)),
                          width_chars=2, max_width_chars=2, xalign=0.5,
                          placeholder_text='--',
                          input_purpose=Gtk.InputPurpose.DIGITS,
                          css_classes=['numeric'])
        entry.update_property([Gtk.AccessibleProperty.LABEL],
                              [f'{self.get_title()}, {name}'])
        entry.connect('changed', self._on_changed)
        entry.connect('activate', lambda _e: self.emit('entry-activated'))
        focus = Gtk.EventControllerFocus()
        # Once the click that gives the focus has placed the cursor.
        focus.connect('enter', lambda _c: GLib.idle_add(
            self._select_all, entry))
        entry.add_controller(focus)
        return entry

    @staticmethod
    def _watch_leave(widget: Gtk.Widget, done) -> None:
        focus = Gtk.EventControllerFocus()
        focus.connect('leave', lambda _c: done())
        widget.add_controller(focus)

    @staticmethod
    def _select_all(entry: Gtk.Entry) -> bool:
        # Not when a digit was already typed since.
        if len(entry.get_text()) == 2:
            entry.select_region(0, -1)
        return GLib.SOURCE_REMOVE

    @property
    def value(self) -> str | None:
        """'HH:MM', or None when empty. Raises ValueError when what is
        typed is not a time of day."""
        hours, minutes = self.hours.get_text(), self.minutes.get_text()
        if not hours and not minutes:
            return None
        return parse_time(f'{hours}:{minutes.zfill(2)}')

    def set_value(self, value: str | None) -> None:
        hours, _sep, minutes = (value or '').partition(':')
        self.hours.set_text(hours)
        self.minutes.set_text(minutes)
        self._typed = False

    def set_invalid(self, invalid: bool) -> None:
        for entry in (self.hours, self.minutes):
            if invalid:
                entry.add_css_class('error')
            else:
                entry.remove_css_class('error')

    def _filter(self, entry: Gtk.Entry, new: str) -> bool:
        """Whether what is typed goes into the field."""
        if new.isascii() and new.isdigit() and len(new) <= 2:
            self._typed = len(entry.get_text()) + len(new) <= 2
            return self._typed
        if len(new) == 1:           # 14:30, 9h30, 21.05
            if (new in ':.hH ' and entry is self.hours
                    and self.hours.get_text()):
                self.minutes.grab_focus()
        elif new.strip():           # a whole time, pasted
            try:
                self.set_value(parse_time(new))
            except ValueError:
                pass
        return False

    def _on_changed(self, entry: Gtk.Entry) -> None:
        typed, self._typed = self._typed, False
        self._refresh_clear()
        self.emit('changed')
        text = entry.get_text()
        # No hour starts with 3 to 9: 930 is 9:30.
        if (typed and entry is self.hours and self._has_focus(entry)
                and (len(text) == 2 or text > '2')):
            self.minutes.grab_focus()

    @staticmethod
    def _has_focus(entry: Gtk.Entry) -> bool:
        root = entry.get_root()
        return root is not None and root.get_focus() is entry.get_delegate()

    def _on_minutes_key(self, _keys, keyval: int, _code, _state) -> bool:
        if keyval == Gdk.KEY_BackSpace and not self.minutes.get_text():
            self.hours.grab_focus()
            return True
        return False

    def _pad_hours(self) -> None:
        text = self.hours.get_text()
        if len(text) == 1:
            self.hours.set_text(text.zfill(2))

    def _complete(self) -> None:
        """Once left, show the time in full: 9 is 09:00."""
        self._pad_hours()
        if self.hours.get_text() and len(self.minutes.get_text()) < 2:
            self.minutes.set_text(self.minutes.get_text().zfill(2))

    def _on_clear(self, _button: Gtk.Button) -> None:
        self.set_value(None)
        self.hours.grab_focus()

    def _refresh_clear(self) -> None:
        filled = bool(self.hours.get_text() or self.minutes.get_text())
        self.clear.set_opacity(1 if filled else 0)
        self.clear.set_sensitive(filled)
