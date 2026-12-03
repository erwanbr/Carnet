# dashboard.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Dashboard tab: the project at a glance, its calendar and agenda."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Gtk

from .map_page import MapPage
from .calendar_view import MonthCalendar
from .covers import CoverArt
from .datepicker import DateRow
from .dates import (day_number, default_day, format_date, format_day,
                    format_period, parse_time)
from .db import EVENT, TASK, AgendaItem
from .widgets import (RecordDialog, clear_box, heading, mark_invalid,
                      plain_row, status_badge)

SAVE_DELAY_MS = 600     # wait for a pause in typing before saving
COMING_UP = 6           # events listed after the selected day


def _time_span(item: AgendaItem) -> str:
    if item.start_time and item.end_time:
        return f'{item.start_time}–{item.end_time}'
    return item.start_time or _('All day')


class DashboardPage(Gtk.ScrolledWindow):
    """Metadata and calendar on the left, the agenda on the right."""

    def __init__(self, window, **kwargs):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER, **kwargs)
        self.window = window
        self._save_source = 0
        self._items: list[AgendaItem] = []

        self.info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            css_classes=['card'], overflow=Gtk.Overflow.HIDDEN)
        self.calendar = MonthCalendar(margin_top=12, margin_bottom=12,
                                      margin_start=12, margin_end=12)
        self.calendar.connect('day-selected', lambda _cal: self._show_day())
        calendar_card = Gtk.Box(css_classes=['card'])
        calendar_card.append(self.calendar)

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                       width_request=320)
        side.append(self.info)
        side.append(calendar_card)
        # Located media, pins and GPS tracks (the whole map: a button).
        self.map = MapPage(window, compact=True, css_classes=['card'],
                           overflow=Gtk.Overflow.HIDDEN)
        side.append(self.map)

        self.day_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                 spacing=12, css_classes=['card',
                                                          'day-panel'])
        self.todo = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            spacing=12)
        self.coming = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=12)
        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24,
                       hexpand=True)
        for widget in (self.day_panel, self.todo, self.coming):
            main.append(widget)

        self.columns = Gtk.Box(spacing=24, margin_top=24, margin_bottom=24,
                               margin_start=24, margin_end=24)
        self.side, self.main = side, main
        self.columns.append(side)
        self.columns.append(main)
        self.set_child(Adw.Clamp(maximum_size=1200, child=self.columns))

        self.refresh()
        self.calendar.select(default_day(self.project.start_date,
                                         self.project.end_date),
                             emit=False)
        self._show_day()

    @property
    def db(self):
        return self.window.db

    def set_narrow(self, narrow: bool) -> None:
        """In one column, the agenda of the day comes first."""
        if narrow:
            self.columns.reorder_child_after(self.side, self.main)
        else:
            self.columns.reorder_child_after(self.main, self.side)

    @property
    def project(self):
        return self.window.project

    # -- metadata ---------------------------------------------------------

    def refresh(self) -> None:
        """Rebuild everything from the database."""
        self._build_info()
        project = self.project
        self.calendar.set_period(
            date.fromisoformat(project.start_date)
            if project.start_date else None,
            date.fromisoformat(project.end_date)
            if project.end_date else None)
        self._reload_agenda()

    def _build_info(self) -> None:
        clear_box(self.info)
        project = self.project
        cover = CoverArt(height=150)
        cover.set_cover(project.cover_path)
        self.info.append(cover)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                       margin_top=14, margin_bottom=16,
                       margin_start=16, margin_end=16)
        title = Gtk.Label(label=project.title, xalign=0, wrap=True,
                          css_classes=['title-2'])
        body.append(title)

        line = Gtk.Box(spacing=12)
        badge = status_badge(project.status())
        if badge is not None:
            line.append(badge)
        period = format_period(project.start_date, project.end_date)
        line.append(Gtk.Label(label=period or _('No dates yet'),
                              css_classes=['dim-label']))
        body.append(line)

        for names, icon in ((project.places, 'mark-location-symbolic'),
                            (project.tags, None)):
            if not names:
                continue
            wrap = Adw.WrapBox(child_spacing=6, line_spacing=4)
            for name in names:
                if icon:
                    chip = Gtk.Box(spacing=4, css_classes=['dim-label'])
                    chip.append(Gtk.Image(icon_name=icon, pixel_size=12))
                    chip.append(Gtk.Label(label=name))
                else:
                    chip = Gtk.Label(label=f'#{name}',
                                     css_classes=['accent', 'caption'])
                wrap.append(chip)
            body.append(wrap)

        self.summary = Gtk.Entry(
            text=project.summary,
            placeholder_text=_('What is this project about?'))
        self.summary.connect('changed', self._on_summary_changed)
        # Leaving it, its start shows again and nothing stays selected.
        leave = Gtk.EventControllerFocus()
        leave.connect('leave', lambda _c: (
            self.summary.select_region(0, 0),
            self.summary.set_position(0)))
        self.summary.add_controller(leave)
        self.summary.set_position(0)
        body.append(self.summary)

        people = self.db.project_people(project.id)
        if people:
            body.append(heading(_('People'), margin_top=4))
            for person in people:
                text = person['name']
                if person['role']:
                    text = f'{text} · {person["role"]}'
                body.append(Gtk.Label(label=text, xalign=0, wrap=True))

        edit = Gtk.Button(label=_('Edit Project…'), halign=Gtk.Align.START,
                          action_name='win.edit-project',
                          margin_top=4)
        body.append(edit)
        self.info.append(body)

    def _on_summary_changed(self, _entry) -> None:
        if self._save_source:
            GLib.source_remove(self._save_source)
        self._save_source = GLib.timeout_add(SAVE_DELAY_MS,
                                             self._save_summary)

    def _save_summary(self) -> bool:
        self._save_source = 0
        summary = self.summary.get_text()
        if summary != self.project.summary:
            self.db.set_summary(self.project.id, summary)
            self.project.summary = summary
        return GLib.SOURCE_REMOVE

    def flush(self) -> None:
        """Save the summary now if it is waiting to be saved."""
        if self._save_source:
            GLib.source_remove(self._save_source)
            self._save_summary()

    # -- agenda -----------------------------------------------------------

    def _reload_agenda(self) -> None:
        self._items = self.db.agenda(self.project.id)
        self.calendar.set_busy({
            date.fromisoformat(item.day) for item in self._items
            if item.day and not (item.kind == TASK and item.done)})
        self._show_day()
        app = self.window.get_application()
        if getattr(app, 'calendar', None) is not None:
            app.calendar.changed()      # copied to GNOME's calendar

    def _show_day(self) -> None:
        day = self.calendar.selected
        iso = day.isoformat()
        self._build_day_panel(day, [i for i in self._items if i.day == iso])
        self._build_todo(iso)
        self._build_coming(iso)

    def _build_day_panel(self, day: date, items: list[AgendaItem]) -> None:
        panel = self.day_panel
        clear_box(panel)
        is_today = day == date.today()
        if is_today:
            panel.add_css_class('today')
        else:
            panel.remove_css_class('today')

        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                         hexpand=True)
        overline = _('Today') if is_today else ''
        number = day_number(day, self.project.start_date)
        if number is not None and (not self.project.end_date
                                   or day.isoformat()
                                   <= self.project.end_date):
            part = _('Day %d of the reportage') % number
            overline = f'{overline} · {part}' if overline else part
        if overline:
            titles.append(Gtk.Label(label=overline, xalign=0,
                                    css_classes=['day-overline']))
        titles.append(Gtk.Label(label=format_day(day).capitalize(),
                                xalign=0, wrap=True,
                                css_classes=['title-1']))

        add_event = Gtk.Button(
            child=Adw.ButtonContent(icon_name='x-office-calendar-symbolic',
                                    label=_('New Event')),
            css_classes=['suggested-action'] if is_today else [])
        add_event.connect('clicked',
                          lambda _btn: self._open_dialog(None, EVENT))
        add_task = Gtk.Button(
            child=Adw.ButtonContent(icon_name='checkbox-checked-symbolic',
                                    label=_('New Task')))
        add_task.connect('clicked',
                         lambda _btn: self._open_dialog(None, TASK))
        buttons = Gtk.Box(spacing=6, valign=Gtk.Align.START)
        buttons.append(add_event)
        buttons.append(add_task)

        top = Gtk.Box(spacing=12)
        top.append(titles)
        top.append(buttons)
        panel.append(top)

        if not items:
            panel.append(Gtk.Label(
                label=_('Nothing planned for this day.'), xalign=0,
                css_classes=['dim-label']))
            return
        panel.append(self._item_list(items, show_day=False))

    def _build_todo(self, iso: str) -> None:
        clear_box(self.todo)
        tasks = [i for i in self._items if i.kind == TASK and i.day != iso]
        open_tasks = [t for t in tasks if not t.done]
        done = [t for t in tasks if t.done]
        if not tasks:
            return
        self.todo.append(heading(_('To Do')))
        if open_tasks:
            self.todo.append(self._item_list(open_tasks, show_day=True))
        if done:
            expander = Gtk.Expander(label=ngettext(
                '%d task done', '%d tasks done', len(done)) % len(done))
            expander.set_child(self._item_list(done, show_day=True,
                                               margin_top=12))
            self.todo.append(expander)

    def _build_coming(self, iso: str) -> None:
        clear_box(self.coming)
        events = [i for i in self._items
                  if i.kind == EVENT and i.day and i.day > iso][:COMING_UP]
        if events:
            self.coming.append(heading(_('Coming Up')))
            self.coming.append(self._item_list(events, show_day=True))

    def _item_list(self, items: list[AgendaItem], show_day: bool,
                   **props) -> Gtk.ListBox:
        box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                          css_classes=['boxed-list'], **props)
        for item in items:
            box.append(self._item_row(item, show_day))
        return box

    def _item_row(self, item: AgendaItem, show_day: bool) -> Adw.ActionRow:
        details = [d for d in (item.location, item.details) if d]
        row = plain_row(item.title, ' · '.join(details), subtitle_lines=2,
                        activatable=True)
        if item.kind == TASK:
            check = Gtk.CheckButton(active=item.done,
                                    valign=Gtk.Align.CENTER,
                                    tooltip_text=_('Done'))
            check.connect('toggled', self._on_task_toggled, item)
            row.add_prefix(check)
            if item.done:
                row.add_css_class('task-done')
        else:
            row.add_prefix(Gtk.Label(label=_time_span(item), xalign=0,
                                     width_chars=11,
                                     css_classes=['numeric', 'event-time']))
        if show_day and item.day:
            when = date.fromisoformat(item.day)
            label = Gtk.Label(label=format_date(
                when, with_year=when.year != date.today().year),
                css_classes=['dim-label', 'numeric'])
            if (item.kind == TASK and not item.done
                    and when < date.today()):
                label.set_css_classes(['error', 'numeric'])
                label.set_tooltip_text(_('Overdue'))
            row.add_suffix(label)
        row.add_suffix(Gtk.Image(icon_name='go-next-symbolic',
                                 css_classes=['dim-label']))
        row.connect('activated',
                    lambda _row: self._open_dialog(item, item.kind))
        return row

    def _on_task_toggled(self, check: Gtk.CheckButton,
                         item: AgendaItem) -> None:
        item.done = check.get_active()
        self.db.save_agenda_item(item)
        # Let the check mark animate before the lists are rebuilt.
        GLib.timeout_add(250, self._reload_later)

    def _reload_later(self) -> bool:
        self._reload_agenda()
        return GLib.SOURCE_REMOVE

    def show_item(self, item: AgendaItem) -> None:
        """Show an event or task (from the global search)."""
        if item.day:
            self.calendar.select(date.fromisoformat(item.day))
        self._open_dialog(item, item.kind)

    def _open_dialog(self, item: AgendaItem | None, kind: str) -> None:
        AgendaDialog(self.project.id, kind, self.calendar.selected,
                     self._save_item, self._delete_item,
                     item=item).present(self.window)

    def _save_item(self, item: AgendaItem) -> None:
        self.db.save_agenda_item(item)
        if item.day:
            self.calendar.select(date.fromisoformat(item.day), emit=False)
        self._reload_agenda()

    def _delete_item(self, item: AgendaItem) -> None:
        self.db.delete_agenda_item(item.id)
        self._reload_agenda()
        self.window.toast(_('Event deleted') if item.kind == EVENT
                          else _('Task deleted'))


class AgendaDialog(RecordDialog):
    """Create or edit an event or a task."""

    def __init__(self, project_id: int, kind: str, day: date,
                 on_save: Callable[[AgendaItem], None],
                 on_delete: Callable[[AgendaItem], None],
                 item: AgendaItem | None = None):
        editing = item is not None
        self._item = item
        self._project_id = project_id
        if editing:
            title = _('Edit Event') if kind == EVENT else _('Edit Task')
        else:
            title = _('New Event') if kind == EVENT else _('New Task')
        super().__init__(title, editing, on_save,
                         lambda: on_delete(item))

        self.kind = Adw.ToggleGroup(halign=Gtk.Align.CENTER)
        self.kind.add(Adw.Toggle(name=EVENT, label=_('Event')))
        self.kind.add(Adw.Toggle(name=TASK, label=_('Task')))
        self.kind.set_active_name(kind)
        self.kind.connect('notify::active-name', self._on_kind_changed)

        self.title_row = Adw.EntryRow(title=_('Title'))
        self.day_row = DateRow(_('Day'))
        self.start_row = Adw.EntryRow(title=_('Start time (e.g. 9:30)'))
        self.end_row = Adw.EntryRow(title=_('End time'))
        self.location_row = Adw.EntryRow(title=_('Place'))
        self.details_row = Adw.EntryRow(title=_('Details'))
        group = Adw.PreferencesGroup()
        for row in (self.title_row, self.day_row, self.start_row,
                    self.end_row, self.location_row, self.details_row):
            group.add(row)
        self.content.append(self.kind)
        self.content.append(group)

        if editing:
            self.title_row.set_text(item.title)
            self.start_row.set_text(item.start_time or '')
            self.end_row.set_text(item.end_time or '')
            self.location_row.set_text(item.location)
            self.details_row.set_text(item.details)
            day = date.fromisoformat(item.day) if item.day else None
        self.day_row.set_value(day)

        for row in (self.title_row, self.start_row, self.end_row):
            row.connect('changed', self.refresh)
        self.day_row.connect('changed', self.refresh)
        self.title_row.connect('entry-activated', lambda _row: self.save())
        self.set_focus(self.title_row)
        self._on_kind_changed()

    def _on_kind_changed(self, *_args) -> None:
        is_event = self.kind.get_active_name() == EVENT
        for row in (self.start_row, self.end_row, self.location_row):
            row.set_visible(is_event)
        self.day_row.set_title(_('Day') if is_event else _('Due'))
        self.refresh()

    def _times(self) -> tuple[str | None, str | None] | None:
        """The start and end times, or None when one is invalid."""
        try:
            start = parse_time(self.start_row.get_text())
        except ValueError:
            start = ''
        try:
            end = parse_time(self.end_row.get_text())
        except ValueError:
            end = ''
        mark_invalid(self.start_row, start == '' or (end and not start))
        mark_invalid(self.end_row, end == '' or bool(
            start and end and end < start))
        if start == '' or end == '' or (end and not start) or (
                start and end and end < start):
            return None
        return start, end

    def validate(self) -> bool:
        is_event = self.kind.get_active_name() == EVENT
        times = self._times() if is_event else (None, None)
        if not is_event:
            mark_invalid(self.start_row, False)
            mark_invalid(self.end_row, False)
        missing_day = is_event and self.day_row.value is None
        self.day_row.set_subtitle(
            _('An event needs a day') if missing_day else '')
        return (bool(self.title_row.get_text().strip())
                and times is not None and not missing_day)

    def collect(self) -> AgendaItem:
        kind = self.kind.get_active_name()
        start, end = self._times() if kind == EVENT else (None, None)
        day = self.day_row.value
        item = self._item or AgendaItem(None, self._project_id, kind, '')
        item.kind = kind
        item.title = self.title_row.get_text()
        item.day = day.isoformat() if day else None
        item.start_time, item.end_time = start, end
        item.location = (self.location_row.get_text().strip()
                         if kind == EVENT else '')
        item.details = self.details_row.get_text().strip()
        if kind == EVENT:
            item.done = False
        return item
