"""Pre-cull in the real light table: looked at, ticked, one star given,
undone. Run by test_carnet.py, as its own process, with a home of its own
(`shots`: a folder for pictures). What is seen of each photo is given
here: `precull` itself is tested with the rest."""
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import date
from pathlib import Path

import gi

gi.require_version('Gdk', '4.0')
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk  # noqa: E402

import carnet  # noqa: E402

Gio.resources_register(Gio.Resource.load(str(
    Path(carnet.__file__).parent.parent / 'carnet.gresource')))
from carnet import precull  # noqa: E402
from carnet.application import CarnetApplication  # noqa: E402
from carnet.db import Media, Project  # noqa: E402
from carnet.precull import Look  # noqa: E402

TODAY = date.today().isoformat()
DONE = []
SHOTS = Path(sys.argv[1]) if len(sys.argv) > 1 else None
# name, second, rating, what is seen of it
PHOTOS = [('4211', 0, 0, Look(1.5)), ('4212', 0, 0, Look(1.7)),
          ('4213', 1, 0, Look(1.4)), ('4300', 60, 0, Look(0.4)),
          ('4301', 120, 3, Look(0.4)), ('4302', 180, 0, Look(1.5)),
          ('4303', 240, -1, Look(1.5)),
          ('4304', 300, 0, Look(1.5, light=precull.TOO_DARK))]


def spin(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        GLib.MainContext.default().iteration(False)
        time.sleep(0.002)


def ok(cond, message):
    DONE.append(bool(cond))
    print('PASS' if cond else 'FAIL', message, flush=True)


def shot(name):
    if SHOTS is not None:
        spin(0.6)
        subprocess.run(['import', '-window', 'root',
                        str(SHOTS / f'{name}.png')], check=False)


def shown(table):
    return [table.selection.get_model().get_item(i).media.uuid
            for i in range(table.selection.get_model().get_n_items())]


def seen(todo, _folder, _threads, stop, moved):
    looks = {}
    for count, uuid in enumerate(todo):
        if stop.is_set():
            break
        time.sleep(0.05)
        looks[uuid] = next(p[3] for p in PHOTOS if p[0] == uuid)
        moved(count + 1)
    return looks, {u: [*todo[u][1], look.dump()] for u, look in looks.items()}


class App(CarnetApplication):
    def do_command_line(self, _line):
        try:
            self.check()
        except Exception:
            traceback.print_exc()
            DONE.append(False)
        print('DONE', sum(DONE), 'of', len(DONE), flush=True)
        self.quit()
        return 0

    def check(self):
        db = self.db
        saved = db.save_project(Project(None, 'Agadez', TODAY, TODAY))
        project = db.get_project(saved.id)
        root = Path(tempfile.mkdtemp())
        db.set_media_root(project.uuid, str(root))
        media = []
        for n, (name, second, rating, _look) in enumerate(PHOTOS):
            picture = GdkPixbuf.Pixbuf.new(
                GdkPixbuf.Colorspace.RGB, False, 8, 900, 600)
            picture.fill((0x306080 + n * 0x1a0d05 << 8 | 0xff) & 0xffffffff)
            path = root / f'{name}.JPG'
            picture.savev(str(path), 'jpeg', [], [])
            media.append(Media(
                None, project.id, 'photo', path.name, path.name,
                path.stat().st_size, f'k{name}', '',
                f'{TODAY}T08:{second // 60:02}:{second % 60:02}',
                camera='Z6', rating=rating, uuid=name))
        db.save_media(media)
        precull.look_at = seen
        self._start(project.id)
        window = next(w for w in self.get_windows() if hasattr(w, 'media'))
        window.stack.set_visible_child_name('media')
        spin(1)
        window.media.open_light_table()
        spin(1)
        table = window.media._table
        table.set_default_size(1280, 840)
        pre = table.pre
        before = shown(table)
        shot('1-table')
        # Stopped, then done.
        pre.start()
        spin(0.12)
        ok(pre.label.get_label().endswith('%') and not pre.on,
           'pre-cull: says how far it is, the table still there')
        pre._on_button()
        spin(0.3)
        ok(not pre.on and pre._stop is None and shown(table) == before
           and 0 < len(precull.kept(db, project)) < len(PHOTOS),
           'pre-cull: stopped, what was seen kept')
        pre.start()
        spin(0.8)
        ok(pre.on and shown(table) == ['4212', '4301', '4302'],
           f'pre-cull: the best, those rated, the good ({shown(table)})')
        ok(table._burst['4212'][1:] == (2, 3, False),
           'pre-cull: says how many the photo stands for')
        ok([c.pre[0].get_visible() and c.pre[0].has_css_class('kept')
            for c in table._cells if c.item is not None] == [True] * 3,
           'pre-cull: each print has its tick')
        table.selection.select_item(0, True)
        shot('2-suggested')
        ok(pre.told(db.media(project.id)[1]) == ['Best of 3', 'Sharp'],
           'pre-cull: says why')
        pre.tabs.set_active_name('left')
        spin(0.3)
        ok(shown(table) == ['4300', '4304', '4211', '4213', '4303'],
           f'pre-cull: left out, a reason after the other ({shown(table)})')
        ok([pre.told(table.selection.get_model().get_item(i).media)[0]
            for i in range(5)] == ['Soft', 'Too dark', '4212 is better',
                                   '4212 is better', 'Rejected'],
           'pre-cull: each says why it is left out')
        shot('3-left-out')
        table.selection.select_item(0, True)
        table._on_key(None, Gdk.KEY_k, 0, 0)
        ok('4300' in pre.kept and shown(table)[0] == '4300',
           'pre-cull: K brings a photo back, where it is until then')
        # Other criteria: what was ticked by hand stays.
        pre.switches['light'].set_active(False)
        spin(0.2)
        ok(pre.kept == {'4212', '4300', '4301', '4302', '4304'}
           and not precull.Criteria.parse(
               db.get_setting('precull', '')).light,
           f'pre-cull: other criteria at once, remembered ({pre.kept})')
        pre.switches['light'].set_active(True)
        pre.tabs.set_active_name('suggested')
        spin(0.3)
        # A star with the usual keys, then the lists again.
        table.selection.select_item(0, True)
        table._on_key(None, Gdk.KEY_2, 0, 0)
        pre.tabs.set_active_name('left')
        pre.tabs.set_active_name('suggested')
        ok(shown(table)[0] == '4212' and table._burst['4212'][1:3] == (2, 3),
           'pre-cull: rated with the usual keys, its group known')
        table.selection.select_item(0, True)
        table._on_key(None, Gdk.KEY_0, 0, 0)
        # The loupe: its group below, a frame of it opened, and on.
        first = table.selection.get_model().get_item(0)
        table._open_loupe(first)
        spin(0.5)
        frames = []
        child = pre.strip.get_first_child()
        while child is not None:
            frames.append(child)
            child = child.get_next_sibling()
        ok(len(frames) == 3 and pre.strip.get_visible()
           and pre.loupe_check.get_visible(),
           'pre-cull: the other frames under the loupe')
        shot('4-loupe')
        frames[0].emit('clicked')
        spin(0.3)
        ok(table._loupe_item.media.uuid == '4211',
           'pre-cull: another frame in the loupe')
        table._on_key(None, Gdk.KEY_x, 0, 0)
        table._on_key(None, Gdk.KEY_Right, 0, 0)
        ok(table._loupe_item.media.uuid == '4300',
           f'pre-cull: on from there ({table._loupe_item.media.uuid})')
        table._on_key(None, Gdk.KEY_Escape, 0, 0)
        spin(0.3)
        pre.menu.popup()
        shot('5-options')
        pre.menu.popdown()
        # Given, undone.
        pre.give()
        spin(0.5)
        ratings = {m.uuid: m.rating for m in db.media(project.id)}
        ok(ratings == {'4211': -1, '4212': 1, '4213': 0, '4300': 1,
                       '4301': 3, '4302': 1, '4303': -1, '4304': 0},
           f'pre-cull: one star to those ticked without any ({ratings})')
        ok(not pre.on and table.header.get_visible()
           and shown(table) == ['4212', '4300', '4301', '4302'],
           f'pre-cull: back, on ★ 1 and more ({shown(table)})')
        shot('6-given')
        pre._undo([(i, 0) for i in table.day_prints()
                   if i.media.uuid in ('4212', '4300', '4302')])
        spin(0.3)
        ratings = {m.uuid: m.rating for m in db.media(project.id)}
        ok(ratings['4212'] == ratings['4300'] == 0 and ratings['4301'] == 3
           and ratings['4211'] == -1, 'pre-cull: undone')
        pre.start()
        spin(0.3)
        ok(pre.on, 'pre-cull: again at once, what was seen is known')
        table._on_key(None, Gdk.KEY_Escape, 0, 0)
        ok(not pre.on and len(shown(table)) == len(before),
           'pre-cull: left with Esc, nothing written')
        table.close()
        spin(0.3)


if __name__ == '__main__':
    app = App()
    app.set_application_id('io.github.erwanbr.CarnetPreCullTest')
    app.set_flags(Gio.ApplicationFlags.HANDLES_COMMAND_LINE
                  | Gio.ApplicationFlags.NON_UNIQUE)
    app.run(['carnet'])
    sys.exit(0 if DONE and all(DONE) else 1)
