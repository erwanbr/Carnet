# calendar_view.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A month calendar that shows the reportage period and the busy days."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date, timedelta
from gettext import gettext as _

from gi.repository import GObject, Gtk

from .dates import format_month, week_start

WEEKS = 6
DAY_CLASSES = ('other-month', 'in-period', 'period-start', 'period-end',
               'today', 'selected', 'busy')


def _add_months(day: date, months: int) -> date:
    """The first day of the month `months` after the month of `day`."""
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


class MonthCalendar(Gtk.Box):
    """A month grid; days of the reportage are tinted, busy days dotted.

    Emits `day-selected` when the person clicks a day; `selected` holds
    it. The week starts on the day the translation chooses.
    """

    __gtype_name__ = 'CarnetMonthCalendar'
    __gsignals__ = {
        'day-selected': (GObject.SignalFlags.RUN_LAST, None, ()),
    }

    def __init__(self, **kwargs):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                         css_classes=['month-calendar'], **kwargs)
        self.selected = date.today()
        self._month = self.selected.replace(day=1)
        self._period: tuple[date | None, date | None] = (None, None)
        self._busy: Collection[date] = ()
        self._days: list[tuple[Gtk.Button, Gtk.Label]] = []
        self._dates: list[date] = []

        previous = Gtk.Button(icon_name='go-previous-symbolic',
                              tooltip_text=_('Previous Month'),
                              css_classes=['flat', 'circular'])
        previous.connect('clicked', lambda _btn: self._shift(-1))
        following = Gtk.Button(icon_name='go-next-symbolic',
                               tooltip_text=_('Next Month'),
                               css_classes=['flat', 'circular'])
        following.connect('clicked', lambda _btn: self._shift(1))
        self.title = Gtk.Label(hexpand=True, css_classes=['heading'])
        today = Gtk.Button(label=_('Today'), css_classes=['flat'])
        today.connect('clicked', lambda _btn: self.select(date.today()))
        header = Gtk.Box(spacing=2)
        for widget in (previous, self.title, following, today):
            header.append(widget)
        self.append(header)

        grid = Gtk.Grid(column_homogeneous=True, row_spacing=2)
        first = week_start()
        monday = date(2024, 1, 1)   # any Monday: names of the weekdays
        for column in range(7):
            name = (monday + timedelta(days=(first + column) % 7))
            grid.attach(Gtk.Label(label=name.strftime('%a'),
                                  css_classes=['caption', 'dim-label']),
                        column, 0, 1, 1)
        for index in range(WEEKS * 7):
            number = Gtk.Label(css_classes=['numeric'])
            dot = Gtk.Box(css_classes=['day-dot'], halign=Gtk.Align.CENTER)
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            content.append(number)
            content.append(dot)
            button = Gtk.Button(child=content, css_classes=['calendar-day'])
            button.connect('clicked', self._on_day_clicked, index)
            grid.attach(button, index % 7, 1 + index // 7, 1, 1)
            self._days.append((button, number))
        self.append(grid)
        self._update()

    def set_period(self, start: date | None, end: date | None) -> None:
        """The days of the reportage (an open end lasts until today)."""
        self._period = (start, end)
        self._update()

    def set_busy(self, days: Collection[date]) -> None:
        """Days that have events or tasks."""
        self._busy = days
        self._update()

    def select(self, day: date, emit: bool = True) -> None:
        """Select `day` and show its month."""
        self.selected = day
        self._month = day.replace(day=1)
        self._update()
        if emit:
            self.emit('day-selected')

    def _shift(self, months: int) -> None:
        self._month = _add_months(self._month, months)
        self._update()

    def _on_day_clicked(self, _button, index: int) -> None:
        self.select(self._dates[index])

    def _in_period(self, day: date) -> bool:
        start, end = self._period
        if start is None:
            return False
        last = end or max(start, date.today())
        return start <= day <= last

    def _update(self) -> None:
        self.title.set_label(format_month(self._month))
        offset = (self._month.weekday() - week_start()) % 7
        first = self._month - timedelta(days=offset)
        self._dates = [first + timedelta(days=i) for i in range(WEEKS * 7)]
        today = date.today()
        for (button, number), day in zip(self._days, self._dates):
            number.set_label(str(day.day))
            flags = {
                'other-month': day.month != self._month.month,
                'in-period': self._in_period(day),
                'period-start': self._in_period(day) and not self._in_period(
                    day - timedelta(days=1)),
                'period-end': self._in_period(day) and not self._in_period(
                    day + timedelta(days=1)),
                'today': day == today,
                'selected': day == self.selected,
                'busy': day in self._busy,
            }
            for css_class in DAY_CLASSES:
                if flags[css_class]:
                    button.add_css_class(css_class)
                else:
                    button.remove_css_class(css_class)
