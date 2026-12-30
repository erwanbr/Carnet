"""The Dashboard and the Maps tab in the real application: run by
test_carnet.py, as its own process (it opens windows), with a home of its
own."""
import sys
import tempfile
import time
import traceback
from datetime import date, timedelta
from pathlib import Path

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gio, GLib, Gtk  # noqa: E402

import carnet  # noqa: E402

Gio.resources_register(Gio.Resource.load(str(
    Path(carnet.__file__).parent.parent / 'carnet.gresource')))
from carnet.application import CarnetApplication  # noqa: E402
from carnet.db import (EVENT, TASK, AgendaItem, Media, Note,  # noqa: E402
                       PersonalDocument, Pin, Project)

TODAY = date.today()
DONE = []


def iso(days=0):
    return (TODAY + timedelta(days=days)).isoformat()


def spin(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        GLib.MainContext.default().iteration(False)
        time.sleep(0.002)


def ok(cond, message):
    DONE.append(bool(cond))
    print('PASS' if cond else 'FAIL', message, flush=True)


def every(top, kind):
    """All the widgets of a kind under one."""
    child = top.get_first_child()
    while child is not None:
        if isinstance(child, kind):
            yield child
        yield from every(child, kind)
        child = child.get_next_sibling()


def texts(top):
    return [w.get_label() for w in every(top, Gtk.Label)
            if w.get_label() and w.get_visible()]


class App(CarnetApplication):
    def do_command_line(self, _line):
        try:
            self.check()
        except Exception:
            traceback.print_exc()
        print('DONE', sum(DONE), 'of', len(DONE), flush=True)
        self.quit()
        return 0

    def check(self):
        db = self.db
        db.set_setting('map_tiles', '0')
        saved = db.save_project(Project(None, 'Agadez', iso(-5), iso(5)))
        project = db.get_project(saved.id)
        who = db.save_person(None, 'Awa', 'Driver')
        db.add_to_project(project.id, who, 'Driver')
        spots = [('08:00', 16.972, 7.989), ('08:30', 16.9721, 7.9891),
                 ('11:00', 16.99, 8.01), ('12:00', None, None)]
        media = [Media(None, project.id, 'photo', f'{day}-{n}.JPG',
                       f'{day}-{n}.JPG', 5, f'k{day}{n}', '',
                       f'{iso(day)}T{at}:00', latitude=lat, longitude=lon,
                       people=[who] if n == 0 else [])
                 for day in (-1, 0) for n, (at, lat, lon) in
                 enumerate(spots)]
        root = Path(tempfile.mkdtemp())
        db.set_media_root(project.uuid, str(root))
        for item in media:
            (root / item.rel_path).write_bytes(b'photo')
        db.save_media(media)
        for title, day, start in (('Market', 0, '09:00'),
                                  ('Fair', 0, None), ('Bus', 1, '06:00')):
            db.save_agenda_item(AgendaItem(None, project.id, EVENT, title,
                                           iso(day), start))
        db.save_agenda_item(AgendaItem(None, project.id, TASK, 'Call',
                                       iso(-1)))
        db.save_note(Note(None, project.id, iso(-1), 'A price', 'x'))
        db.save_pin(Pin(None, project.id, 16.972, 7.989, 'The well'))
        db.save_personal_document(PersonalDocument(
            None, 'passport', '', expires=iso(20)))
        self.open_project(project)
        window = next(w for w in self.get_windows()
                      if hasattr(w, 'dashboard'))
        spin(1.5)
        self.dashboard(window)
        self.maps(window)
        self.dialogs(window, who)
        window.open_people()
        spin(0.3)
        window.open_files()
        window.dashboard.open_documents()
        spin(0.3)
        self.show_manager()
        spin(0.4)
        ok(window.get_application() is None, 'closed with a dialog open')

    def dashboard(self, window):
        page = window.dashboard
        names = [p.get_name() for p in window.stack.get_pages()]
        ok(names == ['dashboard', 'media', 'maps', 'budget', 'notes'],
           f'the tabs ({names})')
        rows = page.exports.card_rows
        said = {k: rows[k].get_subtitle() for k in
                ('people', 'documents', 'copies')}
        ok(said == {'people': '1 person', 'documents': 'Passport to look at',
                    'copies': '8 media in one place only'},
           f'menu: what each holds ({said})')
        ok([a.short for a in page.alerts.alerts] == [
            'Passport', '8 media in one place only'], 'one line of alerts')
        page.show_integrity('1 file is damaged')
        ok(len(page.alerts.alerts) == 3 and page.alerts.alerts[0].serious,
           'a damaged file is told there, first')
        page.show_integrity('')
        spin(0.2)
        ok('Fair' in ' '.join(texts(page._light))
           and [e.title for e in page._light.get_first_child().events]
           == ['Market'], 'today: its events, those of no hour too')
        ok(page.report.get_visible() is False
           and [f[2] for f in page.report.figures()] == ['photos'],
           'today: its figures, not its report')
        ok('Call' in texts(page.todo) and 'Bus' in texts(page.coming),
           'today: the tasks and what is coming')
        page.evening_changed(['a', 'b'])
        ok(page._evening[2].get_label() == '2 to do tonight',
           'today: what is left tonight')
        page.evening_changed([])
        ok(page._evening[2].get_label() == 'Day closed', 'the day closed')
        page.calendar.select(TODAY - timedelta(days=1))
        spin(0.3)
        ok(page.report.get_visible() and page._evening is None
           and not page.coming.get_visible()
           and 'Awa' in texts(page.report)
           and page._given.get_label().startswith('4 photos'),
           'a day gone by: its report, unfolded')
        ok([f[2] for f in page.report.figures()] == ['photos', 'note'],
           'a day gone by: its figures')
        for narrow in (True, False):
            page.set_narrow(narrow)
            window.map.set_narrow(narrow)
            spin(0.2)
            ok(page.report.get_visible() and page.report.narrow == narrow
               and page.columns.stacked == narrow, f'narrow: {narrow}')
        page.calendar.select(TODAY + timedelta(days=1))
        spin(0.2)
        ok(page.report.said is None and not page.report.figures()
           and 'Tasks due earlier' in texts(page.todo),
           'a day to come: nothing to report')

    def maps(self, window):
        page, calendar = window.map, window.dashboard.calendar
        ok(page._stale and not page.stops, 'maps: nothing read unseen')
        window.show_on_map(iso(-1))
        spin(0.6)
        ok([len(s.items) for s in page.stops] == [2]
           and len(page.singles) == 1 and 'The well' in texts(page.panel),
           'maps: a stop where two photos are, named by the pin there')
        ok(page.panel.lost_box.get_visible()
           and page.panel.lost.get_title() == '1 media without a position',
           f'maps: {page.panel.lost.get_title()}')
        page.panel._go(TODAY)
        spin(0.3)
        ok(calendar.selected == TODAY and page.day == iso(),
           'maps: another day, the Dashboard follows')
        page.days.set_active_name('all')
        spin(0.4)
        ok(page.day is None and [len(s.items) for s in page.stops]
           == [4, 2] and len(list(every(page.panel.route,
                                        Gtk.ListBoxRow))) == 2,
           'maps: every day, by place, the days listed')
        button = next(every(page.photo_layer, Gtk.MenuButton))
        button.popup()
        spin(0.3)
        ok(len([b for b in every(button.get_popover(), Gtk.Button)]) >= 2,
           'maps: a stop opens into its photos')
        button.popdown()
        page.viewport.set_zoom_level(5)
        spin(0.5)
        ok(len(page._marks) == 1, 'maps: seen from afar, one mark for all')
        page.viewport.set_zoom_level(15)
        page.map.get_map().center_on(40, 40)
        spin(0.5)
        ok(not page._marks, 'maps: nothing drawn away from what is seen')
        page.days.set_active_name('one')
        spin(0.2)
        window.stack.set_visible_child_name('dashboard')
        spin(0.6)                       # the tabs cross-fade
        calendar.select(TODAY - timedelta(days=1))
        spin(0.3)
        ok(page.day == iso(-1) and page._stale,
           'maps: hidden, it follows the Dashboard without being filled')
        gpx = Path(tempfile.mkdtemp()) / 'day.gpx'
        gpx.write_text(
            '<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
            + ''.join(f'<trkpt lat="{16.97 + n / 100}" lon="7.99"><time>'
                      f'{iso(-1)}T1{n}:00:00Z</time></trkpt>'
                      for n in range(3)) + '</trkseg></trk></gpx>')
        page.import_gpx(gpx)            # from the end of the day
        ok(page.day_points(iso(-1)) == 3 and page.day_points(iso()) == 0,
           'maps: a track imported while it is hidden')
        window.stack.set_visible_child_name('maps')
        spin(0.4)
        ok(len(page._tracks) == 1 and 'km' in page.panel.title.get_label(),
           f'maps: then shown ({page.panel.title.get_label()})')
        ok(all(abs(lat - 16.98) < 0.02 for lat, _lon in page._area())
           and len(page._area()) == 3,
           'maps: a day is framed on its media, not on its whole track')

    def files(self, window):
        row = window.dashboard.exports.card_rows['files']
        # The track of the maps' test is there, in its folder.
        ok(row.get_subtitle() == '1 file', f'files: {row.get_subtitle()}')
        row.emit('activated')
        spin(0.4)
        page, source = window.files, Path(tempfile.mkdtemp()) / 'permit.pdf'
        ok(page.get_mapped() and len(window.stack.get_pages()) == 5,
           'files: in a dialog, no longer a tab')
        source.write_bytes(b'%PDF')
        page.add_files([Gio.File.new_for_path(str(source))])
        spin(0.5)
        ok(row.get_subtitle() == '2 files' and 'permit.pdf' in texts(page),
           'files: one added there, the menu counts it')
        window.toast('Said there')
        spin(0.3)
        ok('Said there' in texts(window._dialogs[page]),
           'files: what is said in passing is over the dialog')
        window._dialogs[page].close()
        spin(0.5)
        ok(page.get_parent() is None and not window._dialogs,
           'files: taken back')
        stored = next(f for f in window.db.files(window.project.id)
                      if f.name == 'permit.pdf')
        window.show_record('file', stored.uuid)
        spin(0.4)
        ok(page.get_mapped() and 'permit.pdf' in texts(page.list),
           'files: one found by the search is shown')
        window.close_dialogs()
        spin(0.5)

    def dialogs(self, window, who):
        for _turn in range(2):
            window.open_people()
            window.open_people()        # twice: one only
            spin(0.4)
            ok(window.people.get_mapped(), 'people: over the tab')
            window._dialogs[window.people].close()
            spin(0.5)
            ok(window.people.get_parent() is None, 'people: taken back')
        window.open_people()
        spin(0.3)
        window.show_person(who)
        spin(0.5)
        ok(window.stack.get_visible_child_name() == 'media'
           and not window.people.get_mapped(),
           'people: their media, the dialog closed')
        self.files(window)
        page = window.dashboard
        page.open_documents()
        spin(0.3)
        page._warned = []
        page._tell_documents()
        ok(len(page._warned) == 1, 'documents: what fails is told again')
        window.get_visible_dialog().force_close()
        spin(0.3)
        ok(set(page.exports.card_rows) == {
            'people', 'documents', 'files', 'copies', 'export', 'border',
            'deliver', 'pitch', 'agency', 'settings'},
           'menu: every action kept')


if __name__ == '__main__':
    app = App()
    app.set_flags(Gio.ApplicationFlags.NON_UNIQUE
                  | Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
    app.run(['carnet'])
    sys.exit(0)
