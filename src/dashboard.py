# dashboard.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Dashboard tab: the project at a glance, its calendar, the day
shown (its light, its agenda, its figures), the report of a day gone by,
and a menu to what has no tab of its own."""

from __future__ import annotations

from collections.abc import Callable
import threading
from datetime import date, datetime, timedelta, timezone
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Gtk, Pango

from . import documents, geo, geonames, sun, weather
from .alerts_card import Alert, AlertsCard
from .geonames import Gazetteer
from .places import place_text

from .export_page import ExportCard
from .day_report_ui import DayReportCard
from .day_band import DayBand, Sky, hour_of
from .calendar_view import MonthCalendar
from .covers import CoverArt
from .datepicker import DateRow, TimeRow
from .dates import (day_number, default_day, format_date, format_day,
                    format_period, upper_first)
from .db import (AUDIO, EVENT, PHOTO, TASK, VIDEO, AgendaItem, Media,
                 StoredFile)
from .documents_ui import DocumentsDialog, project_warnings
from .media import one_each
from .widgets import (RecordDialog, SplitColumns, clear_box, follow,
                      heading, plain_row, status_badge, when_closed, wrap_box)

SAVE_DELAY_MS = 600     # wait for a pause in typing before saving
TILES = 5               # figures in a row
COVER = 84              # px, the height of the cover
EVENING_HOUR = 18       # from then the end of the day is put forward


def _time_span(item: AgendaItem) -> str:
    if item.start_time and item.end_time:
        return f'{item.start_time}–{item.end_time}'
    return item.start_time or _('All day')


def _done_on(task: AgendaItem) -> str:
    """The day a task done was ticked, here: that of its last change."""
    try:
        moment = datetime.fromisoformat(task.updated_at.replace('Z', '+00:00'))
    except ValueError:
        return ''
    return moment.astimezone().date().isoformat()


def contents_of(media: list[Media], files: list[StoredFile]
                ) -> list[tuple[str, str]]:
    """What a project holds, as (icon, text): its photos (one taken in
    RAW+JPEG counts once, though both its files weigh), videos and
    sounds, then the size of its media and of its files. The sizes are
    those noted when they were added: right even with the disk
    unplugged."""
    size = sum(item.size for item in media) + sum(f.size for f in files)
    kinds = [item.kind for item in one_each(media)]
    photos, videos, sounds = (kinds.count(k) for k in (PHOTO, VIDEO, AUDIO))
    parts = []
    if photos:
        parts.append(('camera-photo-symbolic', ngettext(
            '%d photo', '%d photos', photos) % photos))
    if videos:
        parts.append(('camera-video-symbolic', ngettext(
            '%d video', '%d videos', videos) % videos))
    if sounds:
        parts.append(('audio-input-microphone-symbolic', ngettext(
            '%d sound', '%d sounds', sounds) % sounds))
    if size:
        parts.append(('drive-harddisk-symbolic', GLib.format_size(size)))
    return parts


def sort_tasks(tasks: list[AgendaItem], shown: str, today: str) \
        -> tuple[list[AgendaItem], ...]:
    """The tasks overdue, to do, due earlier, coming up and done, seen
    from the day `shown`. Those due earlier are seen from a day to come
    only: not done yet, they are due before it. Those coming up are due
    after that day and after today: what is for today is never put away,
    even seen from a day gone by. Those done are the ones ticked on the
    day shown: an older one is found on the day it was due, or by the
    search."""
    late, now, earlier, later, done = [], [], [], [], []
    for task in tasks:
        if task.done:
            if _done_on(task) == shown:
                done.append(task)
        elif task.day and shown <= today and task.day < today:
            late.append(task)
        elif task.day and today < shown and task.day < shown:
            earlier.append(task)
        elif task.day and task.day > max(shown, today):
            later.append(task)
        else:
            now.append(task)
    return late, now, earlier, later, done


class DashboardPage(Gtk.ScrolledWindow):
    """The project on top; the calendar and the menu on the left, the
    day on the right."""

    def __init__(self, window, **kwargs):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER, **kwargs)
        self.window = window
        self._save_source = 0
        self._items: list[AgendaItem] = []

        self.info = Gtk.Box(spacing=18, css_classes=['card', 'project-head'])
        self.calendar = MonthCalendar(margin_top=12, margin_bottom=12,
                                      margin_start=12, margin_end=12)
        self.calendar.connect('day-selected', lambda _cal: self._show_day())
        self._evening = None
        # Tonight's count: again when the Dashboard is shown, and after
        # a sending (see `evening_changed`).
        window.stack.connect('notify::visible-child',
                             lambda *_a: self.shown())
        cloud = getattr(window.get_application(), 'cloud', None)
        if cloud is not None:
            follow(window, cloud, 'changed',
                   lambda *_a: self.evening_soon())
            # The media arriving on the server, counted as they do.
            follow(window, cloud, 'copies-changed', self._sent_more)
        backup = getattr(window.get_application(), 'backup', None)
        if backup is not None:
            for signal in ('changed', 'progress'):
                follow(window, backup, signal, self._copying)
            when_closed(window, lambda: backup.let_go(window))
        calendar_card = Gtk.Box(css_classes=['card'])
        calendar_card.append(self.calendar)

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        side.append(calendar_card)
        # What has no tab: the people, the documents, the files, the
        # copies, border mode; apart, the exports.
        self.exports = ExportCard(window)
        self.exports.connect('told', lambda _c: self._tell_alerts())
        side.append(self.exports)
        side.append(self.exports.export)
        self._damaged = ''
        self.alerts = AlertsCard()

        self.day_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                 spacing=14, css_classes=['card',
                                                          'day-panel'])
        self.todo = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            spacing=12)
        self.coming = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=12)
        self.agenda = Gtk.Box(spacing=18, homogeneous=True)
        self.agenda.append(self.todo)
        self.agenda.append(self.coming)
        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20,
                       hexpand=True)
        self.report = DayReportCard(self)
        self.alone: set[str] = set()
        for widget in (self.alerts, self.day_panel, self.report,
                       self.agenda):
            main.append(widget)

        # 30 % for the project, 70 % for the day; in a narrow
        # window, one above the other.
        self.side, self.main = side, main
        self.columns = SplitColumns(side, main, 0.30, 24)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20,
                       margin_top=24, margin_bottom=24, margin_start=24,
                       margin_end=24)
        page.append(self.info)
        page.append(self.columns)
        # The threshold at the maximum: below it, the width would also
        # depend on what the cards contain.
        self.set_child(Adw.Clamp(maximum_size=1200,
                                 tightening_threshold=1200, child=page))

        # Each time the dashboard is shown: notes may have been written.
        self.connect('map', lambda _w: self._on_map())
        self.connect('unmap', lambda _w: self.window.cloud.rest(
            'dashboard'))
        self.refresh()
        self.calendar.select(default_day(self.project.start_date,
                                         self.project.end_date),
                             emit=False)
        self._show_day()

    def _on_map(self) -> None:
        self.exports.show_alone()
        self._tell_documents()      # one's own: also in Preferences
        self.window.cloud.watch('dashboard')

    @property
    def db(self):
        return self.window.db

    # -- what is to look at -----------------------------------------------

    def show_integrity(self, text: str) -> None:
        """Files no longer what was imported (Media checks them)."""
        self._damaged = text
        self._tell_alerts()

    def _tell_documents(self) -> None:
        db = self.db
        self._warned = project_warnings(self.window)
        self.exports.show_documents(self._warned, len(
            db.documents(self.project.id)) + len(db.personal_documents()))
        self._tell_alerts()

    def _tell_alerts(self) -> None:
        """All of them in one line: damaged files, documents that would
        fail, copies missing or failing."""
        found = []
        if self._damaged:
            found.append(Alert(
                _('%s since the import (Checks)') % self._damaged,
                self._damaged, True, self.window.media.open_checks))
        for warning in getattr(self, '_warned', []):
            found.append(Alert(
                warning.text, documents.title_of(warning.document),
                warning.serious, self.open_documents))
        note = self.exports.note
        if note is not None and note.style:
            found.append(Alert(note.text, note.text, note.style == 'error',
                               self.open_storage))
        self.alerts.tell(found)

    def open_documents(self) -> None:
        self.documents_dialog = DocumentsDialog(self.window,
                                                self._tell_documents)
        self.documents_dialog.present(self.window)

    def close_documents(self) -> None:
        dialog = getattr(self, 'documents_dialog', None)
        if dialog is not None:
            dialog.force_close()
            self.documents_dialog = None

    def show_copies(self) -> None:
        """How many media exist in one place only (on the row of the
        copies, in Actions)."""
        if getattr(self.window, 'media', None) is None:
            return
        from .copies_dialog import look_at
        self._looked = look_at(self.window)
        self._count_alone()
        dialog = getattr(self, 'copies_dialog', None)
        if dialog is not None:
            dialog.look()
        backup = getattr(self.window.get_application(), 'backup', None)
        if backup is not None:
            backup.soon(self.window)    # onto the disks, if any lacks

    def _copying(self, _backup, uuid: str) -> None:
        """A backup disk is being filled: said on the action's row."""
        if uuid == self.project.uuid:
            self.exports.show_alone()

    def _count_alone(self) -> None:
        from .copies_dialog import alone_of, servers_of
        before = self.alone
        self.alone = alone_of(
            self.window, self._looked.count(servers_of(self.window)))
        # On the action's row, those a mirror waits for are told apart.
        self.exports.alone = len(self.alone - self.awaited())
        self.exports.show_alone()
        if self.alone != before:
            self._report_soon()

    def awaited(self) -> frozenset[str]:
        """On a mirror, the media that have not come yet."""
        page = getattr(self.window, 'cloud', None)
        return page.view().absent if page is not None else frozenset()

    def _report_soon(self) -> None:
        """The copies told in the report of the day: once every few
        seconds during a sending."""
        if not getattr(self, '_report_pending', 0):
            self._report_pending = GLib.timeout_add_seconds(
                3, self._report_later)

    def _report_later(self) -> bool:
        self._report_pending = 0
        if self.window.get_application() is not None and self._showing():
            self.report.copies_changed()    # hidden: once shown again
        return GLib.SOURCE_REMOVE

    def _sent_more(self, _service, uuid: str) -> None:
        """The server holds other media: counted from what was last
        looked at, no file is read again."""
        if uuid != self.project.uuid or \
                getattr(self, '_looked', None) is None:
            return
        self._count_alone()
        self._report_soon()
        dialog = getattr(self, 'copies_dialog', None)
        if dialog is not None:
            dialog.sent_more()

    def open_storage(self, server: bool = False) -> None:
        """Storage & Cloud; `server`: on the page of its server."""
        from .copies_dialog import open_storage
        open_storage(self.window, server)

    def close_storage(self) -> None:
        dialog = getattr(self, 'copies_dialog', None)
        if dialog is not None:
            dialog.let_go()
            dialog.force_close()

    def servers_changed(self) -> None:
        """The Preferences closed: a server added there, or removed."""
        if self.window.cloud.watched:
            self.window.cloud.refresh()

    def follow_cloud(self, page) -> None:
        """What the Cloud's page says, on the row of Actions: read while
        the Dashboard is shown."""
        def told(_page, moved: bool) -> None:
            if moved:
                return
            if getattr(self, '_looked', None) is None:
                self.exports.show_alone()
                return
            before = self.alone
            self._count_alone()
            if self.alone != before:    # a mirror knows what came
                self.report.copies_changed()
                self.evening_soon()
        page.connect('told', told)

    def set_narrow(self, narrow: bool) -> None:
        """In one column, the agenda of the day comes first."""
        self.columns.set_stacked(narrow)
        if getattr(self, '_narrow', False) != narrow:
            self._narrow = narrow
            self.report.set_narrow(narrow)
            self.agenda.set_orientation(
                Gtk.Orientation.VERTICAL if narrow
                else Gtk.Orientation.HORIZONTAL)
            self.agenda.set_homogeneous(not narrow)
            self._show_day()

    _narrow = False

    @property
    def project(self):
        return self.window.project

    # -- metadata ---------------------------------------------------------

    def refresh(self) -> None:
        """Rebuild everything from the database."""
        self._build_info()
        self._tell_documents()
        self.exports.show_people()
        self.exports.show_files()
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
        if project.cover_path:
            cover = CoverArt(COVER, width_request=COVER * 3 // 2,
                             valign=Gtk.Align.CENTER)
            cover.set_cover(project.cover_path)
            self.info.append(cover)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                       hexpand=True, valign=Gtk.Align.CENTER)
        body.append(Gtk.Label(label=project.title, xalign=0, wrap=True,
                              css_classes=['title-1']))
        # Its state, its dates, what it holds: each apart, with its icon.
        self.facts = wrap_box(28, 6)
        badge = status_badge(project.status())
        if badge is not None:
            self.facts.append(badge)
        self.facts.append(_fact(
            'x-office-calendar-symbolic',
            format_period(project.start_date, project.end_date)
            or _('No dates yet')))
        self._contents: list[Gtk.Widget] = []
        self._show_contents()
        body.append(self.facts)
        self.info.append(body)
        self.info.append(Gtk.Button(
            icon_name='document-edit-symbolic', valign=Gtk.Align.CENTER,
            tooltip_text=_('Edit project…'), action_name='win.edit-project',
            css_classes=['flat', 'circular']))

    def _show_contents(self) -> None:
        for fact in self._contents:
            self.facts.remove(fact)
        self._contents = [_fact(icon, text) for icon, text in contents_of(
            self.db.media(self.project.id),
            self.db.files(self.project.id))]
        for fact in self._contents:
            fact.set_tooltip_text(_(
                'Imported media and the project’s files, even when their '
                'disk is not plugged in'))
            self.facts.append(fact)

    def flush(self) -> None:
        """Save what waits to be saved (the export settings' summary)."""
        self.exports.flush()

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
        self._build_day_panel(day)
        self.report.show_day(iso)       # then `day_told`
        self._build_todo(iso)
        self._build_coming(iso)
        self.window.map.follow_day(iso)
        # What is coming only from today on.
        self.coming.set_visible(
            day >= date.today()
            and self.coming.get_first_child() is not None)
        self.agenda.set_visible(self.todo.get_visible()
                                or self.coming.get_visible())

    def _build_day_panel(self, day: date) -> None:
        panel = self.day_panel
        clear_box(panel)
        is_today = day == date.today()
        if is_today:
            panel.add_css_class('today')
        else:
            panel.remove_css_class('today')

        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                         hexpand=True)
        overline = {0: _('Today'), -1: _('Yesterday'),
                    1: _('Tomorrow')}.get((day - date.today()).days, '')
        number = day_number(day, self.project.start_date)
        if number is not None and (not self.project.end_date
                                   or day.isoformat()
                                   <= self.project.end_date):
            part = _('Day %d of the reportage') % number
            overline = f'{overline} · {part}' if overline else part
        if overline:
            titles.append(Gtk.Label(label=overline, xalign=0, wrap=True,
                                    css_classes=['day-overline']))
        titles.append(Gtk.Label(label=upper_first(format_day(day)),
                                xalign=0, wrap=True,
                                css_classes=['title-1']))
        # What the day gave, then its light, its weather.
        self._given = Gtk.Label(xalign=0, wrap=True, visible=False,
                                css_classes=['dim-label'])
        titles.append(self._given)
        self._sun: Sky | None = None
        sky = self._sky(day)
        if sky is not None:
            titles.append(sky)

        add_event = Gtk.Button(
            child=Adw.ButtonContent(icon_name='x-office-calendar-symbolic',
                                    label=_('New event')),
            css_classes=['suggested-action'] if is_today else [])
        add_event.connect('clicked',
                          lambda _btn: self._open_dialog(None, EVENT))
        add_task = Gtk.Button(
            child=Adw.ButtonContent(icon_name='checkbox-checked-symbolic',
                                    label=_('New task')))
        add_task.connect('clicked',
                         lambda _btn: self._open_dialog(None, TASK))
        # Day by day, without going to the calendar.
        steps = Gtk.Box(css_classes=['linked'])
        for icon, tip, shift in (('go-previous-symbolic', _('Previous day'),
                                  -1),
                                 ('go-next-symbolic', _('Next day'), 1)):
            step = Gtk.Button(icon_name=icon, tooltip_text=tip)
            step.connect('clicked', lambda _b, n=shift: self.calendar.select(
                day + timedelta(days=n)))
            steps.append(step)
        memo = Gtk.Button(icon_name='audio-input-microphone-symbolic',
                          tooltip_text=_('Voice memo'))
        memo.connect('clicked',
                     lambda _btn: self.window.notes.record_memo())
        write = Gtk.Button(icon_name='document-edit-symbolic',
                           tooltip_text=_('New note'))
        write.connect('clicked', lambda _btn: self._write_note())
        # The two ways to take a note together: spoken, written.
        tools = Gtk.Box(css_classes=['linked'])
        tools.append(memo)
        tools.append(write)
        buttons = Gtk.Box(spacing=6, valign=Gtk.Align.START)
        buttons.append(steps)
        buttons.append(add_event)
        buttons.append(add_task)
        buttons.append(tools)

        # In a narrow window, the buttons go under the title.
        top = Gtk.Box(spacing=12, orientation=Gtk.Orientation.VERTICAL
                      if self._narrow else Gtk.Orientation.HORIZONTAL)
        top.append(titles)
        top.append(buttons)
        panel.append(top)
        self._light = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=8)
        panel.append(self._light)
        self._tiles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        panel.append(self._tiles)
        self._evening = None
        if is_today:
            self._evening = self._evening_row()
            panel.append(self._evening[0])
            self.evening_changed()

    def day_told(self) -> None:
        """The report read the day shown: its band and its figures."""
        day = self.calendar.selected
        iso = day.isoformat()
        said = self.report.said
        text = self.report.sentence(said) \
            if said is not None and day < date.today() else ''
        self._given.set_label(text)
        self._given.set_visible(bool(text))
        events = [i for i in self._items
                  if i.kind == EVENT and i.day == iso]
        clear_box(self._light)
        if not self._narrow:
            media = getattr(self.window, 'media', None)
            self._light.append(DayBand(
                day, self._sun, events,
                [i for i in getattr(media, '_items', [])
                 if i.raw is None and i.media.day == iso],
                getattr(media, 'loader', None),
                lambda e: self._open_dialog(e, EVENT), self._show_media))
            events = [e for e in events if not e.start_time]
        if events and self._narrow:
            self._light.append(self._item_list(events, show_day=False))
        elif events:
            whole = wrap_box(6, 6)      # at no hour: under the band
            for event in events:
                button = Gtk.Button(
                    label=_('All day') + ' · ' + event.title,
                    tooltip_text='\n'.join(
                        t for t in (event.location, event.details) if t)
                    or None, css_classes=['report-link'])
                button.connect('clicked', lambda _b, e=event:
                               self._open_dialog(e, EVENT))
                whole.append(button)
            self._light.append(whole)
        if day >= date.today() and not any(i.day == iso
                                           for i in self._items):
            self._light.append(Gtk.Label(
                label=_('Nothing planned for this day.'), xalign=0,
                css_classes=['dim-label']))
        self._show_tiles()

    def _show_media(self, uuid: str) -> None:
        self.window.stack.set_visible_child_name('media')
        self.window.media.select_uuid(uuid, on_its_day=True)

    def _show_tiles(self) -> None:
        """The figures of the day."""
        clear_box(self._tiles)
        tiles = [_tile(*figure) for figure in self.report.figures()]
        self._tiles.set_visible(bool(tiles))
        across = 2 if self._narrow else TILES
        self._tiles.set_spacing(8)
        for start in range(0, len(tiles), across):
            row = Gtk.Box(spacing=8, homogeneous=True)
            for tile in tiles[start:start + across]:
                row.append(tile)
            # As wide as those above, when there are fewer.
            for _missing in range(across - len(tiles) + start
                                  if start or len(tiles) < 3 else 0):
                row.append(Gtk.Box())
            self._tiles.append(row)

    def _write_note(self) -> None:
        """A new note, ready to be written in the Notes tab."""
        # Shown first: a hidden page cannot take the focus.
        self.window.stack.set_visible_child_name('notes')
        self.window.notes.new_note()

    # -- the sun and the weather of a day ----------------------------------

    def _where(self, day: date) -> tuple[float, float, str, str] | None:
        """(latitude, longitude, country, what it is) of where the reporter
        is that day: its located media, else those of the nearest day,
        else the project's first place found in GeoNames, else, as a last
        resort, where GNOME says the computer is (asked only then)."""
        media_page = getattr(self.window, 'media', None)
        here = getattr(self, '_here', None)
        located = [i.media for i in getattr(media_page, '_items', [])
                   if i.media.latitude is not None
                   and i.media.longitude is not None
                   and len(i.media.day) == 10]
        gazetteer = self._gazetteer()
        if located:
            nearest = min({m.day for m in located}, key=lambda d: abs((
                date.fromisoformat(d) - day).days))
            points = [(m.latitude, m.longitude) for m in located
                      if m.day == nearest]
            lat = sorted(p[0] for p in points)[len(points) // 2]
            lon = sorted(p[1] for p in points)[len(points) // 2]
            found = gazetteer.nearest(lat, lon) if gazetteer else None
            return (lat, lon, found[1] if found else '',
                    place_text(*found) if found else '')
        place = self.first_place()
        if place is not None:
            return place
        if here is not None:
            found = gazetteer.nearest(*here) if gazetteer else None
            return (here[0], here[1], found[1] if found else '',
                    place_text(*found) if found else _('this computer'))
        self.locate_computer()
        return None

    def first_place(self) -> tuple[float, float, str, str] | None:
        """(latitude, longitude, country, name) of the project's first
        place found in GeoNames."""
        gazetteer = self._gazetteer()
        for place in self.project.places if gazetteer else []:
            found = gazetteer.find(place)
            if found is not None:
                return found[0], found[1], found[2], place
        return None

    def locate_computer(self) -> None:
        """Ask GNOME (GeoClue) where the computer is, at the precision of
        a town, once; GNOME's Location Services and its permission
        decide. The day's line follows. Spoken to over D-Bus, in a
        thread: libgeoclue crashed Carnet at its start (GLib 2.90)."""
        if getattr(self, '_locating', False):
            return
        self._locating = True
        app_id = self.window.get_application().get_application_id() \
            or 'io.github.erwanbr.Carnet'

        def work() -> None:
            here = locate(app_id)
            if here is not None:
                GLib.idle_add(self._located, here)

        threading.Thread(target=work, daemon=True).start()

    def _located(self, here: tuple[float, float]) -> bool:
        self._here = here
        if self.window.get_application() is not None:   # still open
            self._show_day()
        return GLib.SOURCE_REMOVE

    def country_at(self, latitude: float, longitude: float) -> str:
        """The country of a point ('' unknown), for its time zone: the
        nearest town of GeoNames, else the nearest of the reportage's
        places, else this computer's country if it is not far."""
        gazetteer = self._gazetteer()
        found = gazetteer.nearest(latitude, longitude) if gazetteer else None
        if found is not None:
            return found[1]
        known = []
        for place in self.project.places if gazetteer else []:
            where = gazetteer.find(place)
            if where is not None:
                known.append(where)
        return geo.country_near(latitude, longitude, known) or \
            geo.country_near(latitude, longitude, sun.home_places())

    def _gazetteer(self):
        app = self.window.get_application()
        transcriber = getattr(app, 'transcriber', None)
        if transcriber is None:
            return None
        folder = transcriber.models_folder
        if getattr(self, '_gazetteer_of', None) != folder:
            self._gazetteer_of = folder
            self._gazetteer_cache = Gazetteer(folder) \
                if geonames.available(folder) else None
        return self._gazetteer_cache

    def _evening_row(self) -> tuple[Gtk.Button, Gtk.Image, Gtk.Label]:
        """The end of the day, at the foot of its card: what is left
        tonight, checked now."""
        icon = Gtk.Image()
        what = Gtk.Label(xalign=1, ellipsize=Pango.EllipsizeMode.END)
        content = Gtk.Box(spacing=10)
        content.append(icon)
        content.append(Gtk.Label(label=_('End of the day'), xalign=0,
                                 hexpand=True, css_classes=['heading']))
        content.append(what)
        content.append(Gtk.Image(icon_name='go-next-symbolic',
                                 css_classes=['dim-label']))
        row = Gtk.Button(child=content, css_classes=['report-tile',
                                                     'evening'],
                         tooltip_text=_('Copies, sorting, sending, the day '
                                        'written down'))
        row.connect('clicked', lambda _b: self.open_evening())
        return row, icon, what

    def _showing(self) -> bool:
        stack = getattr(self.window, 'stack', None)
        return stack is not None and stack.get_visible_child() is self

    def media_sorted(self) -> None:
        """A photo became a note, or no longer is one, or media came or
        went: counted again."""
        self.report.show_day(self.calendar.selected.isoformat())
        self.evening_changed()

    media_changed = media_sorted

    def veiled_changed(self) -> None:
        """A photo was veiled or shown: the report of the day and the
        map draw theirs again."""
        self.report.show_day(self.calendar.selected.isoformat())
        self.window.map.refresh()

    def evening_changed(self, todo: list[str] | None = None) -> None:
        """Tonight's state shown on the button (and highlighted in the
        evening while something is left). `todo`: as the list of the end
        of the day just found it; else checked again here (the disks as
        last seen), only while the Dashboard is shown: hidden, it is
        checked again once it is shown (see `shown`)."""
        if getattr(self, '_evening', None) is None:
            if self._showing():
                self._show_contents()       # media or files came or went
            return
        row, icon, what = self._evening
        today = date.today().isoformat()
        if todo is None:
            if not self._showing():
                return
            self._show_contents()       # media or files came or went
            from .end_of_day import Evening, remember
            from .end_of_day_window import left_to_do
            todo = left_to_do(self.window, today)
            remember(self.db, self.project.uuid, Evening(today, todo))
        icon.set_from_icon_name('weather-clear-night-symbolic' if todo
                                else 'object-select-symbolic')
        what.set_label(ngettext('%d to do tonight', '%d to do tonight',
                                len(todo)) % len(todo)
                       if todo else _('Day closed'))
        if datetime.now().hour >= EVENING_HOUR and todo:
            row.add_css_class('late')
        else:
            row.remove_css_class('late')

    def shown(self) -> None:
        """The Dashboard is shown again: tonight's count, checked again
        (a note written, photos sorted, a sending while it was hidden),
        and the report of the day shown."""
        if self._showing():
            self.report.show_day(self.calendar.selected.isoformat())
            self.evening_changed()

    def evening_soon(self) -> None:
        """Many changes at once (a sending): counted again once, a few
        seconds after."""
        if not getattr(self, '_evening_pending', 0):
            self._evening_pending = GLib.timeout_add_seconds(
                3, self._evening_later)

    def _evening_later(self) -> bool:
        self._evening_pending = 0
        if self.window.get_application() is not None:   # still open
            self.evening_changed()
        return GLib.SOURCE_REMOVE

    def open_evening(self) -> None:
        from .end_of_day_window import EndOfDayDialog
        EndOfDayDialog(self.window).present(self.window)

    def _sky(self, day: date) -> Gtk.Widget | None:
        """The golden hour and, if allowed, the weather forecast, under
        the day's title; the hours of the sun are for the band."""
        where = self._where(day)
        if where is None:
            return None
        lat, lon, country, label = where
        zone = sun.time_zone(lat, lon, country)
        times = sun.sun_times(day, lat, lon, zone)
        # The texts wrap, the forecast on a line of its own: on one line
        # that could not, a long forecast widened the whole column.
        line = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                       css_classes=['day-sky'])
        hours = wrap_box(12, 2)
        line.append(hours)

        def part(icon: str, text: str, into=hours) -> None:
            box = Gtk.Box(spacing=6)
            box.append(Gtk.Image(icon_name=icon, pixel_size=14))
            box.append(Gtk.Label(label=text, xalign=0, wrap=True))
            into.append(box)

        def hour(moment) -> str:
            return moment.strftime('%H:%M')

        if times.polar:
            self._sun = Sky(polar=times.polar)
        else:
            self._sun = Sky(*(
                hour_of(t, day) if t is not None else None for t in (
                    times.sunrise, times.sunset, times.golden_until,
                    times.golden_from)))
        if times.polar == 'day':
            part('weather-clear-symbolic', _('The sun does not set'))
        elif times.polar == 'night':
            part('weather-clear-night-symbolic', _('The sun does not rise'))
        else:
            # Of a day gone by, the band is enough.
            if times.golden_from is not None and day >= date.today():
                golden = {'morning': hour(times.golden_until),
                          'evening': hour(times.golden_from)}
                part('camera-photo-symbolic',
                     _('Golden hour before %(morning)s and after '
                       '%(evening)s') % golden)
        place = label or f'{lat:.2f}, {lon:.2f}'
        line.set_tooltip_text(
            _('At %(place)s, in the time of %(zone)s') % {
                'place': place, 'zone': str(zone or 'UTC')}
            if zone else _('At %s') % place)
        if self.db.get_setting('weather') == '1' and \
                0 <= (day - date.today()).days < weather.DAYS:
            self._forecast(day, lat, lon, line, part)
        return line

    def _forecast(self, day: date, lat: float, lon: float, line,
                  part) -> None:
        """The day's forecast in `line`, from the cache or Open-Meteo."""
        key = f'weather:{weather.place_key(lat, lon)}'

        def show(forecasts: dict) -> None:
            forecast = forecasts.get(day.isoformat())
            if forecast is None:
                return
            text, icon = weather.describe(forecast.code)
            facts = [f'{forecast.high:.0f}° / {forecast.low:.0f}°', text]
            if forecast.rain:
                facts.append(_('rain %d%%') % forecast.rain)
            if forecast.wind is not None:
                facts.append(_('wind %d km/h') % round(forecast.wind))
            part(icon, ' · '.join(facts), line)

        at, cached = weather.from_json(self.db.get_setting(key))
        if weather.fresh(at):
            show(cached)
            return

        def work() -> None:
            try:
                found = weather.fetch(lat, lon)
            except weather.WeatherError:
                found = None
            GLib.idle_add(done, found)

        db = self.db        # the window may be closed by then

        def done(found) -> bool:
            if found is not None:
                db.set_setting(key, weather.to_json(
                    found, datetime.now(timezone.utc)))
            if line.get_root() is not None:     # still shown
                show(found if found is not None else cached)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _build_todo(self, iso: str) -> None:
        clear_box(self.todo)
        today = date.today().isoformat()
        its = [i for i in self._items if i.kind == TASK and i.day == iso]
        others = [i for i in self._items
                  if i.kind == TASK and i.day != iso]
        # Seen from a day to come, nothing is said overdue: what is late
        # is told on today.
        self._mark_late = iso <= today
        late, open_tasks, earlier, later, done = sort_tasks(
            others, iso, today)
        if iso < today:
            # A day gone by: what was done; its report tells the rest.
            late = open_tasks = earlier = later = []
            done += [t for t in its if t.done]
            its = [] if self.report.get_visible() else [
                t for t in its if not t.done]
        its = sorted(its, key=lambda t: t.done)
        if iso > today:
            groups = [(_('Tasks for that day'), its),
                      (_('Tasks due earlier'), earlier),
                      (_('Tasks without a date'), open_tasks)]
        else:
            groups = [(_('Tasks'), late + its + open_tasks)]
        groups += [(_('Tasks coming up'), later), (_('Tasks done'), done)]
        groups = [(title, items) for title, items in groups if items]
        # Empty, it would still take the space between two sections.
        self.todo.set_visible(bool(groups))
        for title, items in groups:
            self._group(self.todo, title, items, iso)

    def _group(self, into: Gtk.Box, title: str, items: list[AgendaItem],
               iso: str) -> None:
        into.append(heading(title, margin_top=8 if into.get_first_child()
                            else 0))
        into.append(self._item_list(items, show_day=True, its_day=iso))

    def _build_coming(self, iso: str) -> None:
        clear_box(self.coming)
        events = [i for i in self._items
                  if i.kind == EVENT and i.day and i.day > iso]
        if events:
            self._group(self.coming, _('Coming up'), events, iso)

    def _item_list(self, items: list[AgendaItem], show_day: bool,
                   its_day: str = '', **props) -> Gtk.ListBox:
        """`its_day`: the day shown, not said again on its tasks."""
        props.setdefault('css_classes', ['boxed-list'])
        box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, **props)
        for item in items:
            box.append(self._item_row(
                item, show_day and item.day != its_day))
        return box

    def _item_row(self, item: AgendaItem, show_day: bool) -> Adw.ActionRow:
        details = [d for d in (item.location, item.details) if d]
        coming = item.kind == EVENT and show_day and item.day
        if coming:      # its day and its hour, under its name
            details.insert(0, date.fromisoformat(item.day).strftime(
                # Translators: strftime format of the day of an event to
                # come: 'Thu 31 Dec'.
                _('%a %-d %b')) + (
                f', {_time_span(item)}' if item.start_time else ''))
        row = plain_row(item.title, ' · '.join(details), subtitle_lines=2,
                        activatable=True)
        if coming:
            row.add_prefix(Gtk.Image(icon_name='x-office-calendar-symbolic',
                                     css_classes=['accent']))
        elif item.kind == TASK:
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
        if show_day and item.day and item.kind == TASK:
            when = date.fromisoformat(item.day)
            label = Gtk.Label(label=format_date(
                when, with_year=when.year != date.today().year),
                css_classes=['dim-label', 'numeric'])
            if (item.kind == TASK and not item.done
                    and when < date.today()
                    and getattr(self, '_mark_late', True)):
                days = (date.today() - when).days
                label = Gtk.Label(
                    label=ngettext('%d day late', '%d days late', days)
                    % days, valign=Gtk.Align.CENTER,
                    tooltip_text=format_date(when),
                    css_classes=['overdue-text', 'numeric'])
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

    def add_item(self, item: AgendaItem) -> None:
        """An event or a task made from another page."""
        self._save_item(item)
        self.window.toast(_('Added to the agenda'))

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


def _fact(icon: str, text: str) -> Gtk.Widget:
    """One thing to know of the project."""
    fact = Gtk.Box(spacing=8)
    fact.append(Gtk.Image(icon_name=icon, css_classes=['dim-label']))
    fact.append(Gtk.Label(label=text, xalign=0, wrap=True,
                          css_classes=['numeric']))
    return fact


def _tile(icon: str, number: str, what: str, under: str,
          action: Callable[[], None]) -> Gtk.Button:
    """A figure of the day; a click goes to what it counts."""
    words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    labels = [Gtk.Label(label=text, xalign=0,
                        ellipsize=Pango.EllipsizeMode.END,
                        css_classes=[style])
              for text, style in ((number, 'report-number'),
                                  (what, 'report-what'),
                                  (under, 'report-under'))]
    for label in labels:
        words.append(label)
    content = Gtk.Box(spacing=10)
    content.append(Gtk.Image(icon_name=icon, valign=Gtk.Align.START,
                             margin_top=7, css_classes=['dim-label']))
    content.append(words)
    tile = Gtk.Button(child=content, css_classes=['report-tile'],
                      tooltip_text=under or None)
    tile.connect('clicked', lambda _b: action())
    return tile


class AgendaDialog(RecordDialog):
    """Create or edit an event or a task."""

    def __init__(self, project_id: int, kind: str, day: date,
                 on_save: Callable[[AgendaItem], None],
                 on_delete: Callable[[AgendaItem], None],
                 item: AgendaItem | None = None):
        # An item never saved is a new one, already filled.
        editing = item is not None and item.id is not None
        self._item = item
        self._project_id = project_id
        if editing:
            title = _('Edit event') if kind == EVENT else _('Edit task')
        else:
            title = _('New event') if kind == EVENT else _('New task')
        super().__init__(title, editing, on_save,
                         lambda: on_delete(item))

        self.kind = Adw.ToggleGroup(halign=Gtk.Align.CENTER)
        self.kind.add(Adw.Toggle(name=EVENT, label=_('Event')))
        self.kind.add(Adw.Toggle(name=TASK, label=_('Task')))
        self.kind.set_active_name(kind)
        self.kind.connect('notify::active-name', self._on_kind_changed)

        self.title_row = Adw.EntryRow(title=_('Title'))
        self.day_row = DateRow(_('Day'))
        self.start_row = TimeRow(_('Start time'))
        self.end_row = TimeRow(_('End time'))
        self.location_row = Adw.EntryRow(title=_('Place'))
        self.details_row = Adw.EntryRow(title=_('Details'))
        group = Adw.PreferencesGroup()
        for row in (self.title_row, self.day_row, self.start_row,
                    self.end_row, self.location_row, self.details_row):
            group.add(row)
        self.content.append(self.kind)
        self.content.append(group)

        if item is not None:
            self.title_row.set_text(item.title)
            self.start_row.set_value(item.start_time)
            self.end_row.set_value(item.end_time)
            self.location_row.set_text(item.location)
            self.details_row.set_text(item.details)
            day = date.fromisoformat(item.day) if item.day else None
        self.day_row.set_value(day)

        for row in (self.title_row, self.start_row, self.end_row):
            row.connect('changed', self.refresh)
        self.day_row.connect('changed', self.refresh)
        for row in (self.title_row, self.start_row, self.end_row):
            row.connect('entry-activated', lambda _row: self.save())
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
            start = self.start_row.value
        except ValueError:
            start = ''
        try:
            end = self.end_row.value
        except ValueError:
            end = ''
        self.start_row.set_invalid(start == '' or bool(end and not start))
        self.end_row.set_invalid(end == '' or bool(
            start and end and end < start))
        if start == '' or end == '' or (end and not start) or (
                start and end and end < start):
            return None
        return start, end

    def validate(self) -> bool:
        is_event = self.kind.get_active_name() == EVENT
        times = self._times() if is_event else (None, None)
        if not is_event:
            self.start_row.set_invalid(False)
            self.end_row.set_invalid(False)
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


# -- where the computer is (GeoClue, over D-Bus) -------------------------

GEOCLUE = 'org.freedesktop.GeoClue2'
GEOCLUE_CITY = 4                # GClueAccuracyLevel: a town


def locate(app_id: str, wait: float = 30) -> tuple[float, float] | None:
    """(latitude, longitude) of the computer from GeoClue, at the
    precision of a town; None if it cannot or may not tell. Blocking
    (a thread): the service is asked directly, without libgeoclue."""
    from gi.repository import Gio
    props = 'org.freedesktop.DBus.Properties'
    client_if = f'{GEOCLUE}.Client'
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

        def call(path: str, interface: str, method: str,
                 args: GLib.Variant | None = None, reply: str | None = None):
            return bus.call_sync(
                GEOCLUE, path, interface, method, args,
                GLib.VariantType(reply) if reply else None,
                Gio.DBusCallFlags.NONE, 10000, None)

        def get(path: str, interface: str, name: str):
            return call(path, props, 'Get',
                        GLib.Variant('(ss)', (interface, name)),
                        '(v)').unpack()[0]

        client = call('/org/freedesktop/GeoClue2/Manager',
                      f'{GEOCLUE}.Manager', 'GetClient', None,
                      '(o)').unpack()[0]
        for name, value in (('DesktopId', GLib.Variant('s', app_id)),
                            ('RequestedAccuracyLevel',
                             GLib.Variant('u', GEOCLUE_CITY))):
            call(client, props, 'Set',
                 GLib.Variant('(ssv)', (client_if, name, value)))
        call(client, client_if, 'Start')
        try:
            pause = threading.Event()
            for _turn in range(int(wait * 2)):
                where = get(client, client_if, 'Location')
                if where and where != '/':
                    break
                pause.wait(0.5)
            else:
                return None
            return (get(where, f'{GEOCLUE}.Location', 'Latitude'),
                    get(where, f'{GEOCLUE}.Location', 'Longitude'))
        finally:
            try:
                call(client, client_if, 'Stop')
            except GLib.Error:
                pass
    except GLib.Error:
        return None
