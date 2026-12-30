"""The Notes tab in the real application: a note, a memo and a
conversation, all beside the list. Run by test_carnet.py, as its own
process, with a home of its own (`shots`: a folder for pictures)."""
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gio, GLib, Gtk  # noqa: E402

import carnet  # noqa: E402

Gio.resources_register(Gio.Resource.load(str(
    Path(carnet.__file__).parent.parent / 'carnet.gresource')))
from carnet import cohere, interpreter_pane, roles, voice_memo  # noqa: E402
from carnet.application import CarnetApplication  # noqa: E402
from carnet.db import Note, Project  # noqa: E402
from carnet.interpreter import ME, THEM, Turn  # noqa: E402

TODAY = date.today()
DONE = []
SHOTS = Path(sys.argv[1]) if len(sys.argv) > 1 else None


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


class Server:
    """The translation model, without it."""

    def prepare(self, *_args):
        pass

    def stop(self):
        pass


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
        voice_memo.SOURCE = 'audiotestsrc is-live=true wave=ticks'
        interpreter_pane.interpreter.Server = None
        cohere_missing = cohere.missing
        cohere.missing = lambda _folder: ''
        day = (TODAY - timedelta(days=1)).isoformat()
        saved = db.save_project(Project(
            None, 'Agadez', (TODAY - timedelta(days=5)).isoformat(),
            (TODAY + timedelta(days=5)).isoformat()))
        project = db.get_project(saved.id)
        who = db.save_person(None, 'Abdelkader', 'Driver')
        db.add_to_project(project.id, who, 'Driver')
        old = db.save_note(Note(
            None, project.id, day, 'Voice memos',
            '**09:12** · voice memo, 0:34\n\nOne.\n\n'
            '**10:00** · voice memo, 0:10\n\nTwo.',
            body_format='markdown', role=roles.VOICE))
        text = db.save_note(Note(
            None, project.id, TODAY.isoformat(), 'Au marché au bétail',
            'Les prix ont doublé depuis novembre. Les éleveurs descendent '
            'leurs bêtes plus tôt que d’habitude, faute de fourrage.\n\n'
            'Alhassane, 54 ans, vend trois chameaux pour payer l’école de '
            'ses filles.', body_format='markdown'))
        self._start(project.id)
        window = next(w for w in self.get_windows()
                      if hasattr(w, 'notes'))
        window.set_default_size(1280, 840)
        notes = window.notes
        window.stack.set_visible_child_name('notes')
        spin(1)
        rows = [r for r in self.rows(notes)]
        ok([r.note.id for r in rows] == [text.id, old.id]
           and notes._note.id == text.id,
           'notes: the latest day first, its last note shown')
        shot('1-note')
        body = notes.body
        body.grab_focus()
        body.buffer.select_range(body.buffer.get_iter_at_offset(20),
                                 body.buffer.get_iter_at_offset(60))
        spin(0.6)
        ok(notes.format_bar.get_visible(), 'notes: styles over a selection')
        shot('2-selection')
        body.buffer.place_cursor(body.buffer.get_start_iter())
        spin(0.5)
        ok(not notes.format_bar.get_visible(), 'notes: and only then')
        notes.list.select_row(rows[1])
        spin(0.3)
        ok(notes.body.lines()[0].startswith('09:12') and not notes._head,
           'notes: the memos of a day of before are as they were')

        # A memo.
        notes.record_memo()
        spin(2.2)
        ok(notes.panes.get_visible_child_name() == 'memo'
           and notes.recording.length != '0:00'
           and window.stack.get_page(notes).get_needs_attention(),
           'memo: recorded beside the list, the tab marked')
        shot('3-record')
        notes.list.select_row(self.rows(notes)[0])
        spin(0.3)
        ok(notes.panes.get_visible_child_name() == 'note'
           and notes.listening, 'memo: another note read meanwhile')
        notes.record_memo()
        notes.recording.stop()
        spin(2.5)
        memo = notes._note
        ok(memo.role == roles.VOICE and notes._head
           and notes.sound.sound is not None and not notes.listening
           and not window.stack.get_page(notes).get_needs_attention(),
           'memo: a note of its own, with its sound, at once')
        head = memo.body.partition('\n')[0]
        notes.body.buffer.insert(notes.body.buffer.get_end_iter(), ' More')
        notes.flush()
        ok(db.record_by_uuid(Note, 'notes', memo.uuid).body.startswith(head)
           and head not in '\n'.join(notes.body.lines()),
           'memo: its first line kept, not shown')
        shot('4-memo')
        notes.sound.toggle()
        spin(0.8)
        ok(notes.sound.heard > 0, 'memo: heard')
        sound = notes._sound_of(memo)
        notes._delete_now(memo, sound)
        spin(0.3)
        ok(sound.id not in [f.id for f in db.files(project.id)]
           and memo.id not in [n.id for n in db.notes(project.id)],
           'memo: deleted with its recording')

        # A conversation.
        person = db.project_people(project.id)[0]
        window.open_interpreter(person)
        spin(0.5)
        pane = notes.interpreter
        shot('5-interpreter')
        pane.server, pane._busy = Server(), False
        pane.banner.set_revealed(False)
        now = datetime.now()
        for turn in (
                Turn(ME, 'Qui l’a fermée ?', 'fr', 'من أغلقه؟', 'ar', now,
                     b'x'),
                Turn(THEM, 'لا أحد يقول. السائقون ينتظرون في دركو.', 'ar',
                     'Personne ne le dit. Les chauffeurs attendent à '
                     'Dirkou.', 'fr', now, b'x'),
                Turn(ME, 'Combien de camions attendent ?', 'fr',
                     'كم شاحنة تنتظر؟', 'ar', now, b'x')):
            pane._busy = True
            pane._finish(turn, '')
        spin(0.3)
        kept = db.record_by_uuid(Note, 'notes', pane.note.uuid)
        ok(kept.title == 'Abdelkader' and kept.body.count('\n> ') == 3
           and [r.live for r in self.rows(notes)].count('talk') == 1
           and kept.id not in [r.note.id for r in self.rows(notes)
                               if r.note],
           'conversation: written as it goes, one line in the list')
        shot('6-conversation')
        pane.full.set_active(True)
        spin(0.8)
        ok(not notes.split.get_show_sidebar(), 'conversation: full screen')
        shot('7-full')
        pane.full.set_active(False)
        pane.finish()
        spin(0.6)
        ok(notes._note.id == kept.id and notes._head
           and set(notes.voices.names.values()) >= {'Abdelkader'}
           and not any(r.live for r in self.rows(notes)),
           'conversation: over, its note shown, each name known')
        shot('8-conversation-kept')
        # Discarded while a sentence is on its way: nothing is left.
        notes.interpret()
        pane._busy = True
        pane._finish(turn, '')
        pane._busy = True
        gone = pane.note.id
        pane.discard()
        pane._finish(turn, '')
        spin(0.3)
        ok(gone not in [n.id for n in db.notes(project.id)]
           and pane.note is None and not pane.turns,
           'conversation: discarded, the sentence on its way too')
        # Closed while recording: the memo is kept.
        count = len(db.notes(project.id))
        notes.record_memo()
        spin(1)
        window.close()
        spin(2)
        ok(len(db.notes(project.id)) == count + 1
           and window not in self.get_windows(),
           'memo: kept when the window is closed')
        cohere.missing = cohere_missing

    @staticmethod
    def rows(notes):
        found, row = [], notes.list.get_first_child()
        while row is not None:
            if isinstance(row, Gtk.ListBoxRow):
                found.append(row)
            row = row.get_next_sibling()
        return found


if __name__ == '__main__':
    app = App()
    app.set_application_id('io.github.erwanbr.CarnetNotesTest')
    app.set_flags(Gio.ApplicationFlags.HANDLES_COMMAND_LINE
                  | Gio.ApplicationFlags.NON_UNIQUE)
    app.run(['carnet'])
    sys.exit(0 if DONE and all(DONE) else 1)
