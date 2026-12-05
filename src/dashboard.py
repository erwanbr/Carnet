# dashboard.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Dashboard tab: the project at a glance, its calendar and agenda."""

from __future__ import annotations

from collections.abc import Callable
import threading
from datetime import date, datetime, timedelta, timezone
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gdk, GLib, Gtk

from . import day_report, geonames, sun, weather
from .geonames import Gazetteer
from .places import place_text
from .budget import format_amount

from .export_page import ExportCard
from .shotlist_ui import ShotListCard
from .map_page import MapPage, SquareThumb
from .calendar_view import MonthCalendar
from .covers import CoverArt
from .datepicker import DateRow
from .dates import (day_number, default_day, format_date, format_day,
                    format_period, parse_time, upper_first)
from .db import AUDIO, EVENT, PHOTO, TASK, VIDEO, AgendaItem
from .media import duration_text
from .thumbnails import thumbnail_file
from .checkin_ui import CheckinCard
from .documents_ui import DocumentsCard
from .widgets import (RecordDialog, SplitColumns, clear_box, heading,
                      mark_invalid, plain_row, status_badge)

SAVE_DELAY_MS = 600     # wait for a pause in typing before saving
COMING_UP = 6           # events listed after the selected day
EVENING_HOUR = 18       # from then the end of the day is put forward
REPORT_PHOTOS = 5       # the best of a day: one large, four beside
REPORT_THUMB = 104      # px, the small ones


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
        # Deliveries, the PDF for an editor, the other exports.
        self.exports = ExportCard(window)
        side.append(self.exports)
        # Visa, accreditation, one's passport: what would fail.
        self.alerts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=6, margin_top=24, margin_start=24,
                              margin_end=24, visible=False)
        self.documents = DocumentsCard(window, self.alerts)
        side.append(self.documents)

        self.day_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                 spacing=12, css_classes=['card',
                                                          'day-panel'])
        self.todo = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            spacing=12)
        self.coming = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=12)
        # The pictures the story needs, and those still missing.
        self.shots = ShotListCard(window)
        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24,
                       hexpand=True)
        # Located media, pins and GPS tracks (the whole map: a button).
        self.map = MapPage(window, compact=True, css_classes=['card'],
                           overflow=Gtk.Overflow.HIDDEN)
        # What a day gone by gave (photos, people, places, spending…),
        # shown softly when another day comes.
        self.report_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                  css_classes=['card'])
        self.report_reveal = Gtk.Revealer(
            child=self.report_box, reveal_child=True,
            transition_type=Gtk.RevealerTransitionType.CROSSFADE,
            transition_duration=280)
        self.report = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              visible=False)
        self.report.append(self.report_reveal)
        self._report_day = ""
        for widget in (self.day_panel, self.report, self.todo, self.shots,
                       self.coming, self.map):
            main.append(widget)

        # 30 % for the project, 70 % for the day; in a narrow
        # window, one above the other.
        side.set_size_request(-1, -1)
        self.side, self.main = side, main
        self.columns = SplitColumns(side, main, 0.30, 24, margin_top=24,
                                    margin_bottom=24, margin_start=24,
                                    margin_end=24)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        page.append(CheckinCard(window))    # "I'm safe"
        page.append(self.alerts)        # documents that would fail
        # Files no longer what was imported (Media checks them).
        self.integrity = Gtk.Box(spacing=10, margin_top=6, margin_start=24,
                                 margin_end=24, visible=False,
                                 css_classes=['anonymity-banner'])
        self.integrity.append(Gtk.Image(icon_name='dialog-warning-symbolic'))
        self.integrity_label = Gtk.Label(xalign=0, wrap=True, hexpand=True)
        self.integrity.append(self.integrity_label)
        page.append(self.integrity)
        page.append(self.columns)
        self.set_child(Adw.Clamp(maximum_size=1200, child=page))

        # Each time the dashboard is shown: notes may have been written.
        self.connect('map', lambda _w: self.exports.update_actions())
        self.refresh()
        self.calendar.select(default_day(self.project.start_date,
                                         self.project.end_date),
                             emit=False)
        self._show_day()

    @property
    def db(self):
        return self.window.db

    def show_integrity(self, text: str, serious: bool = True) -> None:
        self.integrity_label.set_label(text)
        self.integrity.set_css_classes(['anonymity-banner' if serious
                                        else 'document-notice'])
        self.integrity.set_visible(bool(text))

    def show_copies(self) -> None:
        """How many media exist in one place only (on the row of the
        copies, in Actions)."""
        if getattr(self.window, 'media', None) is None:
            return
        from .copies_dialog import count_of
        # Told on the action's row only, not as an alert.
        self.exports.alone = len(count_of(self.window).alone())
        self.exports.update_actions()

    def _open_copies(self) -> None:
        from .copies_dialog import CopiesDialog
        CopiesDialog(self.window).present(self.window)

    def set_narrow(self, narrow: bool) -> None:
        """In one column, the agenda of the day comes first."""
        self.columns.set_stacked(narrow)
        if getattr(self, '_narrow', None) != narrow:
            self._narrow = narrow
            self._report_day = ''
            self._build_report(self.calendar.selected.isoformat())

    @property
    def project(self):
        return self.window.project

    # -- metadata ---------------------------------------------------------

    def refresh(self) -> None:
        """Rebuild everything from the database."""
        self._build_info()
        if hasattr(self, 'documents'):
            self.documents.refresh()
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

        edit = Gtk.Button(label=_('Edit project…'), halign=Gtk.Align.START,
                          action_name='win.edit-project',
                          margin_top=4)
        body.append(edit)
        self.info.append(body)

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
        self._build_day_panel(day, [i for i in self._items if i.day == iso])
        self._build_report(iso)
        self._build_todo(iso)
        self.shots.refresh()
        self._build_coming(iso)
        self.map.set_day(iso)           # the media of that day
        # A day gone by: what it gave first, its agenda greyed; what is
        # coming only from today on.
        past = day < date.today()
        if past:
            self.main.reorder_child_after(self.report, None)
        else:
            self.main.reorder_child_after(self.report, self.day_panel)
        for widget in (self.day_panel, self.todo):
            if past:
                widget.add_css_class('day-gone')
            else:
                widget.remove_css_class('day-gone')
        self.coming.set_visible(not past)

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
        titles.append(Gtk.Label(label=upper_first(format_day(day)),
                                xalign=0, wrap=True,
                                css_classes=['title-1']))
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
        # The field's tools together: a memo, a conversation.
        talk = Gtk.Button(icon_name='carnet-interpreter-symbolic',
                          tooltip_text=_('Interpreter (Ctrl+T)'),
                          action_name='win.interpreter')
        tools = Gtk.Box(css_classes=['linked'])
        tools.append(memo)
        tools.append(talk)
        buttons = Gtk.Box(spacing=6, valign=Gtk.Align.START)
        buttons.append(steps)
        buttons.append(add_event)
        buttons.append(add_task)
        buttons.append(tools)

        # Tonight's list on the right, under the buttons, beside the
        # weather.
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                        valign=Gtk.Align.START)
        right.append(buttons)
        if is_today:
            right.append(self._evening_button())

        top = Gtk.Box(spacing=12)
        top.append(titles)
        top.append(right)
        panel.append(top)

        if not items:
            panel.append(Gtk.Label(
                label=_('Nothing planned for this day.'), xalign=0,
                css_classes=['dim-label']))
            return
        panel.append(self._item_list(items, show_day=False))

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
        for place in self.project.places if gazetteer else []:
            found = gazetteer.find(place)
            if found is not None:
                return found[0], found[1], found[2], place
        if here is not None:
            found = gazetteer.nearest(*here) if gazetteer else None
            return (here[0], here[1], found[1] if found else '',
                    place_text(*found) if found else _('this computer'))
        self.locate_computer()
        return None

    def locate_computer(self) -> None:
        """Ask GNOME (GeoClue) where the computer is, at the precision of
        a town, once; GNOME's Location Services and its permission
        decide. The day's line follows."""
        if getattr(self, '_locating', False):
            return
        try:
            import gi
            gi.require_version('Geoclue', '2.0')
            from gi.repository import Geoclue
        except (ImportError, ValueError):
            return
        self._locating = True

        def found(_source, result) -> None:
            try:
                simple = Geoclue.Simple.new_finish(result)
                location = simple.get_location()
                self._here = (location.get_property('latitude'),
                              location.get_property('longitude'))
            except GLib.Error:
                return
            self._show_day()

        Geoclue.Simple.new(self.window.get_application().get_application_id()
                           or 'io.github.erwanbr.Carnet',
                           Geoclue.AccuracyLevel.CITY, None, found)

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

    def _evening_button(self) -> Gtk.Button:
        """The end of the day: what is left tonight, as last checked."""
        content = Adw.ButtonContent(icon_name='weather-clear-night-symbolic',
                                    label=_('End of the day'))
        button = Gtk.Button(child=content, halign=Gtk.Align.END,
                            css_classes=['evening-pill'],
                            tooltip_text=_('Copies, sorting, sending, the '
                                           'day written down, the '
                                           'check-in'))
        button.connect('clicked', lambda _b: self.open_evening())
        self._evening = (button, content)
        self.evening_changed()
        return button

    def evening_changed(self) -> None:
        """Tonight's state shown on the button (and highlighted in the
        evening while something is left)."""
        from .end_of_day_window import evening_label
        button, content = getattr(self, '_evening', (None, None))
        if button is None:
            return
        today = date.today().isoformat()
        words = evening_label(self.db, self.project, today)
        content.set_label(_('End of the day') + (f' · {words}'
                                                 if words else ''))
        from .end_of_day import recall
        evening = recall(self.db, self.project.uuid, today)
        late = datetime.now().hour >= EVENING_HOUR
        wanted = late and (evening is None or not evening.closed)
        if wanted:
            button.add_css_class('suggested-action')
        else:
            button.remove_css_class('suggested-action')

    def open_evening(self) -> None:
        from .end_of_day_window import EndOfDayDialog
        EndOfDayDialog(self.window).present(self.window)

    def _sky(self, day: date) -> Gtk.Widget | None:
        """Sunrise, sunset, the golden hour and, if allowed, the weather
        forecast: one line under the day's title."""
        where = self._where(day)
        if where is None:
            return None
        lat, lon, country, label = where
        zone = sun.time_zone(lat, lon, country)
        times = sun.sun_times(day, lat, lon, zone)
        line = Gtk.Box(spacing=6, css_classes=['day-sky'])

        def part(icon: str, text: str) -> None:
            if line.get_first_child() is not None:
                line.append(Gtk.Label(label='·', css_classes=['dim-label']))
            line.append(Gtk.Image(icon_name=icon, pixel_size=14))
            line.append(Gtk.Label(label=text))

        def hour(moment) -> str:
            return moment.strftime('%H:%M')

        if times.polar == 'day':
            part('weather-clear-symbolic', _('The sun does not set'))
        elif times.polar == 'night':
            part('weather-clear-night-symbolic', _('The sun does not rise'))
        else:
            part('daytime-sunrise-symbolic', hour(times.sunrise))
            part('daytime-sunset-symbolic', hour(times.sunset))
            if times.golden_from is not None:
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
            part(icon, ' · '.join(facts))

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

        def done(found) -> bool:
            if found is not None:
                self.db.set_setting(key, weather.to_json(
                    found, datetime.now(timezone.utc)))
            if line.get_root() is not None:     # still shown
                show(found if found is not None else cached)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _build_report(self, iso: str) -> None:
        """The report of a day gone by: what it gave, each thing a way
        to it. The best photos as a contact sheet, the counts on one
        line, who, where, what was spent, walked and written beside."""
        clear_box(self.report_box)
        window = self.window
        media_page = getattr(window, 'media', None)
        if media_page is None or iso >= date.today().isoformat():
            self.report.set_visible(False)
            return
        items = {item.media.uuid: item for item in media_page._items}
        track = [point for _stored, t in getattr(self.map, '_tracks', [])
                 for point in t.points]
        stars = self.db.get_setting(f'deliver_stars:{self.project.uuid}',
                                    '3')
        said = day_report.report(
            iso, [item.media for item in items.values()],
            self.db.transactions(self.project.id),
            self.db.notes(self.project.id), media_page.people_names(),
            track, self.db.transcribed(self.project.id),
            int(stars) if stars.isdigit() and int(stars) > 0 else 3,
            best=REPORT_PHOTOS)
        if said.empty:
            self.report.set_visible(False)
            return

        def media(kind=None, person=None, text='') -> None:
            window.stack.set_visible_child_name('media')
            media_page.show_filtered(iso, kind, person, text)

        def table() -> None:
            window.stack.set_visible_child_name('media')
            media_page.show_filtered(iso)
            media_page.open_light_table()

        def link(label: str, action, tip: str = '') -> Gtk.Button:
            button = Gtk.Button(label=label, css_classes=['report-link'],
                                tooltip_text=tip or None)
            button.connect('clicked', lambda _b: action())
            return button

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                      margin_top=16, margin_bottom=18, margin_start=18,
                      margin_end=18)
        # The title, and what the day gave in numbers.
        head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        head.append(Gtk.Label(label=_('Day report'), xalign=0,
                              css_classes=['title-3']))
        counts = Adw.WrapBox(child_spacing=2, line_spacing=2)
        for text, action, tip in self._report_counts(said, media, table):
            counts.append(link(text, action, tip))
        head.append(counts)
        box.append(head)

        # Side by side; one above the other in a narrow window.
        body = Gtk.Box(spacing=24, orientation=Gtk.Orientation.VERTICAL
                       if getattr(self, '_narrow', False)
                       else Gtk.Orientation.HORIZONTAL)
        if said.best:
            body.append(self._contact_sheet(said.best, items, media_page))
        facts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                        hexpand=True, valign=Gtk.Align.START)
        for icon, title, buttons in self._report_facts(said, iso, link,
                                                       media):
            line = Gtk.Box(spacing=10)
            line.append(Gtk.Image(icon_name=icon, valign=Gtk.Align.START,
                                  margin_top=4, tooltip_text=title,
                                  css_classes=['dim-label']))
            wrap = Adw.WrapBox(child_spacing=4, line_spacing=4,
                               hexpand=True)
            for button in buttons:
                wrap.append(button)
            line.append(wrap)
            facts.append(line)
        if facts.get_first_child() is not None:
            body.append(facts)
        box.append(body)
        self.report_box.append(box)
        # Shown softly, each time another day comes.
        self.report.set_visible(True)
        if self._report_day != iso:
            self._report_day = iso
            self.report_reveal.set_reveal_child(False)
            GLib.idle_add(lambda: (self.report_reveal.set_reveal_child(True),
                                   False)[1])

    @staticmethod
    def _report_counts(said, media, table) -> list[tuple]:
        """(text, action, tooltip) of the counts of a day."""
        counts = []
        if said.photos:
            counts.append((ngettext('%d photo', '%d photos', said.photos)
                           % said.photos, lambda: media(PHOTO), ''))
        if said.kept:
            counts.append((ngettext('%d kept', '%d kept', said.kept)
                           % said.kept, table, _('Light table')))
        if said.rejected:
            counts.append((ngettext('%d rejected', '%d rejected',
                                    said.rejected) % said.rejected, table,
                           _('Light table')))
        if said.videos:
            counts.append((ngettext(
                '%(n)d video (%(t)s)', '%(n)d videos (%(t)s)',
                said.videos) % {'n': said.videos,
                                't': duration_text(said.video_seconds)},
                lambda: media(VIDEO), ''))
        if said.sounds:
            counts.append((ngettext(
                '%(n)d sound (%(t)s)', '%(n)d sounds (%(t)s)',
                said.sounds) % {'n': said.sounds,
                                't': duration_text(said.sound_seconds)},
                lambda: media(AUDIO), ''))
        if said.transcribed:
            counts.append((ngettext(
                '%d interview transcribed', '%d interviews transcribed',
                said.transcribed) % said.transcribed,
                lambda: media(AUDIO), ''))
        return counts

    def _report_facts(self, said, iso: str, link, media) -> list[tuple]:
        """(icon, title, buttons) of who, where, spent, walked, written."""
        window = self.window
        rows = []
        if said.people:
            rows.append(('avatar-default-symbolic', _('People'), [
                link(name, lambda p=pid: media(person=p))
                for name, pid in zip(said.people, said.people_ids)]))
        if said.places:
            rows.append(('mark-location-symbolic', _('Places'), [
                link(place, lambda t=place: media(text=t))
                for place in said.places]))
        if said.spent:
            rows.append(('carnet-wallet-symbolic', _('Spent'), [link(
                ' · '.join(format_amount(cents, currency) for currency,
                           cents in sorted(said.spent.items())),
                lambda: window.stack.set_visible_child_name('budget'))]))
        if said.km >= 0.1:
            rows.append(('find-location-symbolic', _('Track'), [
                link(_('%.1f km') % said.km, lambda: self._map_of(iso))]))
        if said.notes:
            rows.append(('document-edit-symbolic', _('Notes'), [
                link(title, lambda u=uuid: window.show_record('note', u))
                for title, uuid in zip(said.notes, said.note_uuids)]))
        return rows

    def _contact_sheet(self, best: list, items: dict,
                       media_page) -> Gtk.Widget:
        """The best photos of the day: the first large, the others
        beside it in two rows, as on a contact sheet."""
        window = self.window
        grid = Gtk.Grid(column_spacing=6, row_spacing=6,
                        valign=Gtk.Align.START, halign=Gtk.Align.START)
        small = REPORT_THUMB
        for index, found in enumerate(best):
            item = items.get(found.uuid)
            size = small * 2 + 6 if index == 0 else small
            picture = SquareThumb(size, self._thumbnail(found, item))
            button = Gtk.Button(child=picture,
                                css_classes=['flat', 'report-photo'],
                                overflow=Gtk.Overflow.HIDDEN,
                                tooltip_text='★' * found.rating or None)
            button.connect('clicked', lambda _b, u=found.uuid: (
                window.stack.set_visible_child_name('media'),
                media_page.select_uuid(u, on_its_day=True)))
            if index == 0:
                grid.attach(button, 0, 0, 2, 2)
            else:
                grid.attach(button, 2 + (index - 1) // 2, (index - 1) % 2,
                            1, 1)
        return grid

    def _thumbnail(self, media, item) -> Gdk.Texture | None:
        """The thumbnail of a media, even before Media has loaded it."""
        if item is not None and item.texture is not None:
            return item.texture
        path = thumbnail_file(self.window.thumbnails_dir, media.uuid)
        if path is None:
            return None
        try:
            return Gdk.Texture.new_from_filename(str(path))
        except GLib.Error:
            return None

    def _map_of(self, iso: str) -> None:
        """The big map, on the media and track of a day."""
        from .map_page import MapWindow
        window = MapWindow(self.window)
        window.page.set_day(iso)
        window.present()

    def _build_todo(self, iso: str) -> None:
        clear_box(self.todo)
        tasks = [i for i in self._items if i.kind == TASK and i.day != iso]
        today = date.today().isoformat()
        # Seen from a day to come, nothing is said overdue: what is late
        # is told on today and the days gone by.
        self._mark_late = iso <= today
        late = [t for t in tasks if not t.done and t.day and t.day < today
                and self._mark_late]
        open_tasks = [t for t in tasks if not t.done and t not in late]
        done = [t for t in tasks if t.done]
        if not tasks:
            return
        if late:
            # Not done in time: first, in red, before what is to come.
            title = Gtk.Box(spacing=6)
            title.append(Gtk.Image(icon_name='dialog-warning-symbolic',
                                   css_classes=['error']))
            title.append(Gtk.Label(
                label=ngettext('%d task overdue', '%d tasks overdue',
                               len(late)) % len(late),
                xalign=0, css_classes=['heading', 'error']))
            self.todo.append(title)
            self.todo.append(self._item_list(late, show_day=True,
                                             css_classes=['boxed-list',
                                                          'overdue-list']))
        if open_tasks or not late:
            self.todo.append(heading(_('To do'),
                                     margin_top=12 if late else 0))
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
            self.coming.append(heading(_('Coming up')))
            self.coming.append(self._item_list(events, show_day=True))

    def _item_list(self, items: list[AgendaItem], show_day: bool,
                   **props) -> Gtk.ListBox:
        props.setdefault('css_classes', ['boxed-list'])
        box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, **props)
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
                    and when < date.today()
                    and getattr(self, '_mark_late', True)):
                days = (date.today() - when).days
                label = Gtk.Label(
                    label=ngettext('%d day late', '%d days late', days)
                    % days, valign=Gtk.Align.CENTER,
                    tooltip_text=format_date(when),
                    css_classes=['overdue-pill', 'numeric'])
                row.add_css_class('overdue')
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
