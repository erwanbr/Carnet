# route_panel.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Beside the map: the route of a day, stop after stop, or the days."""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gtk, Pango

from . import day_report
from .calendar_view import MonthCalendar
from .dates import day_number, format_day, upper_first
from .db import AUDIO, PHOTO, VIDEO
from .widgets import clear_box, plain_row, wrap_box

PANEL_WIDTH = 360       # px
SHOWN = 4               # thumbnails of a stop; the others in Media


def best_of(items: list):
    """The media a stop is shown by: a photo, the best rated, and never
    a hidden one if there is another."""
    return max(items, key=lambda i: (not i.media.veiled,
                                     i.media.kind == PHOTO,
                                     i.media.kind == VIDEO, i.media.rating))


def count_text(items: list) -> str:
    """« 3 photos · 1 sound »."""
    kinds = Counter(i.media.kind for i in items)
    parts = []
    if kinds[PHOTO]:
        parts.append(ngettext('%d photo', '%d photos', kinds[PHOTO])
                     % kinds[PHOTO])
    if kinds[VIDEO]:
        parts.append(ngettext('%d video', '%d videos', kinds[VIDEO])
                     % kinds[VIDEO])
    if kinds[AUDIO]:
        parts.append(ngettext('%d sound', '%d sounds', kinds[AUDIO])
                     % kinds[AUDIO])
    return ' · '.join(parts)


class RoutePanel(Gtk.Box):
    """The card on the left of the Maps tab; `page` is its MapPage."""

    def __init__(self, page):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,
                         width_request=PANEL_WIDTH, css_classes=['card'],
                         hexpand=False,
                         overflow=Gtk.Overflow.HIDDEN)
        self.page = page
        self.overline = Gtk.Label(xalign=0, css_classes=['day-overline'],
                                  ellipsize=Pango.EllipsizeMode.END)
        self.title = Gtk.Label(xalign=0, wrap=True, max_width_chars=16,
                               css_classes=['title-2'])
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                         hexpand=True)
        titles.append(self.overline)
        titles.append(self.title)
        # Day by day, or chosen in the calendar: the Dashboard's day too.
        self.steps = Gtk.Box(css_classes=['linked'],
                             valign=Gtk.Align.CENTER)
        for icon, tip, shift in (('go-previous-symbolic', _('Previous day'),
                                  -1),
                                 ('go-next-symbolic', _('Next day'), 1)):
            step = Gtk.Button(icon_name=icon, tooltip_text=tip)
            step.connect('clicked', lambda _b, n=shift: self._go(
                date.fromisoformat(self.page.its_day) + timedelta(days=n)))
            self.steps.append(step)
        self.calendar = MonthCalendar(margin_top=6, margin_bottom=6,
                                      margin_start=6, margin_end=6)
        self.calendar.connect('day-selected', self._on_day_chosen)
        self.chooser = Gtk.MenuButton(
            icon_name='x-office-calendar-symbolic',
            tooltip_text=_('Choose a day'), valign=Gtk.Align.CENTER,
            popover=Gtk.Popover(child=self.calendar))
        top = Gtk.Box(spacing=6, margin_top=16, margin_bottom=12,
                      margin_start=16, margin_end=16)
        for widget in (titles, self.steps, self.chooser):
            top.append(widget)
        self.append(top)
        # The media the map cannot show, and what to do about them.
        self.lost = Adw.ActionRow(use_markup=False, activatable=True)
        self.lost.add_prefix(Gtk.Image(icon_name='dialog-warning-symbolic',
                                       css_classes=['warning']))
        self.lost.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))
        self.lost.connect('activated', lambda _r: self._place())
        self.lost_box = Gtk.ListBox(
            css_classes=['boxed-list', 'route-lost'], margin_start=16,
            margin_end=16, margin_bottom=14,
            selection_mode=Gtk.SelectionMode.NONE)
        self.lost_box.append(self.lost)
        self.append(self.lost_box)
        self.route = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                             margin_start=16, margin_end=16,
                             margin_bottom=16)
        self.append(Gtk.ScrolledWindow(
            child=self.route, vexpand=True, min_content_height=120,
            hscrollbar_policy=Gtk.PolicyType.NEVER))

    def _place(self) -> None:
        if self.page.on_track:
            self.page.locate.emit('clicked')
        else:
            self.page.choose_gpx()

    def _go(self, day: date) -> None:
        """The day is one for the whole project: the Dashboard's."""
        self.page.window.dashboard.calendar.select(day)
        self.page.set_day(day.isoformat())

    def _on_day_chosen(self, _calendar) -> None:
        self.chooser.popdown()
        self._go(self.calendar.selected)

    def fill(self) -> None:
        page = self.page
        project = page.project
        clear_box(self.route)
        self.calendar.set_period(
            date.fromisoformat(project.start_date)
            if project.start_date else None,
            date.fromisoformat(project.end_date)
            if project.end_date else None)
        days = Counter(i.media.day for i in page.window.media._items
                       if i.raw is None and i.media.latitude is not None
                       and i.media.longitude is not None
                       and len(i.media.day) == 10)
        self.calendar.set_busy({date.fromisoformat(d) for d in days})
        self.calendar.select(date.fromisoformat(page.its_day), emit=False)
        self.steps.set_visible(page.day is not None)
        self.chooser.set_visible(page.day is not None)
        self.lost_box.set_visible(page.waiting > 0)
        self.lost.set_title(ngettext(
            '%d media without a position', '%d media without a position',
            page.waiting) % page.waiting)
        self.lost.set_subtitle(
            _('Locate with the GPS track') if page.on_track
            else _('Import a track to locate them'))
        if page.day is None:
            self._fill_days(days)
        else:
            self._fill_route(page.day)

    # -- every day --------------------------------------------------------

    def _fill_days(self, days: Counter) -> None:
        self.overline.set_label(_('Whole reportage'))
        self.title.set_label(ngettext('%d day on the map',
                                      '%d days on the map', len(days))
                             % len(days))
        if not days:
            self._nothing(_('No media has a position yet.'))
            return
        box = Gtk.ListBox(css_classes=['boxed-list'], margin_top=2,
                          selection_mode=Gtk.SelectionMode.NONE)
        for iso in sorted(days):
            day = date.fromisoformat(iso)
            number = day_number(day, self.page.project.start_date)
            text = ngettext('%d media', '%d media', days[iso]) % days[iso]
            if number is not None:
                text = _('Day %d') % number + ' · ' + text
            row = plain_row(upper_first(format_day(day)), text,
                            activatable=True)
            row.add_suffix(Gtk.Image(icon_name='go-next-symbolic',
                                     css_classes=['dim-label']))
            row.connect('activated', lambda _r, d=day: self._go(d))
            box.append(row)
        self.route.append(box)

    # -- one day ----------------------------------------------------------

    def _fill_route(self, iso: str) -> None:
        page = self.page
        day = date.fromisoformat(iso)
        today = (day - date.today()).days
        name = {0: _('Today'), -1: _('Yesterday'), 1: _('Tomorrow')}.get(
            today) or upper_first(format_day(day))
        number = day_number(day, page.project.start_date)
        if number is not None:
            name += ' · ' + _('Day %d') % number
        self.overline.set_label(name)
        km = sum(day_report.length_km([(p[1], p[2]) for p in track.points])
                 for _stored, track in page._tracks)
        parts = [_('%.1f km') % km] if km >= 0.1 else []
        if page.stops:
            parts.append(ngettext('%d stop', '%d stops', len(page.stops))
                         % len(page.stops))
        self.title.set_label(', '.join(parts) or (
            _('No stop') if page.singles else _('Nothing on the map')))
        last = len(page.stops) - 1
        for index, stop in enumerate(page.stops):
            self.route.append(self._stop(index + 1, stop, index == last))
        if page.singles:
            self.route.append(Gtk.Label(
                label=_('On the way'), xalign=0, margin_top=4,
                margin_bottom=6, css_classes=['report-section']))
            self.route.append(self._thumbs(page.singles, 12))
        if not page.stops and not page.singles:
            self._nothing(_('No media of that day has a position.'))

    def _nothing(self, text: str) -> None:
        self.route.append(Gtk.Label(label=text, xalign=0, wrap=True,
                                    css_classes=['dim-label']))

    def _thumbs(self, items: list, most: int) -> Gtk.Widget:
        wrap = wrap_box(6, 6)
        for item in items[:most]:
            wrap.append(self.page.thumb_button(item, 52))
        if len(items) > most:
            more = Gtk.Button(label='+%d' % (len(items) - most),
                              css_classes=['flat', 'report-rest'],
                              height_request=52, width_request=44,
                              tooltip_text=_('All the media'))
            more.connect('clicked', lambda _b: self._all(items[0]))
            wrap.append(more)
        return wrap

    def _all(self, item) -> None:
        self.page.window.stack.set_visible_child_name('media')
        self.page.window.media.show_filtered(item.media.day)

    def _stop(self, number: int, stop, last: bool) -> Gtk.Widget:
        page = self.page
        line = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        line.append(Gtk.Label(label=str(number), css_classes=[
            'route-number', 'numeric'], halign=Gtk.Align.CENTER))
        if not last:
            line.append(Gtk.Box(css_classes=['route-line'], vexpand=True,
                                halign=Gtk.Align.CENTER))
        first, until = stop.hours
        hours = first if first == until else f'{first}–{until}'
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        words.append(Gtk.Label(label=page.stop_name(stop), xalign=0,
                               css_classes=['heading'],
                               ellipsize=Pango.EllipsizeMode.END))
        words.append(Gtk.Label(
            label=' · '.join(t for t in (hours, count_text(stop.items))
                             if t), xalign=0,
            css_classes=['dim-label', 'caption', 'numeric']))
        there = Gtk.Button(child=words, hexpand=True,
                           css_classes=['flat', 'route-stop'],
                           tooltip_text=_('Show on the map'))
        there.connect('clicked', lambda _b: page._go_to(
            stop.latitude, stop.longitude, 16))
        top = Gtk.Box(spacing=2)
        top.append(there)
        if not page.named(stop):
            name = Gtk.Button(icon_name='document-edit-symbolic',
                              valign=Gtk.Align.CENTER,
                              css_classes=['flat', 'circular'],
                              tooltip_text=_('Name this place (a pin)'))
            name.connect('clicked', lambda _b: page.name_stop(stop))
            top.append(name)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                       hexpand=True, margin_bottom=0 if last else 18)
        body.append(top)
        body.append(self._thumbs(stop.items, SHOWN))
        whole = Gtk.Box(spacing=10, margin_bottom=12 if last else 0,
                        vexpand=False)
        whole.append(line)
        whole.append(body)
        return whole
